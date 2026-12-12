"""
Bitcoin OpenTimestamps integration.
Uses the OpenTimestamps calendar servers — NOT OP_RETURN (excluded per BIP-177, 2025-2026).
"""

import hashlib
import io
import logging

from app.core.config import settings

logger = logging.getLogger(__name__)


async def submit_hash(content_hash: bytes) -> bytes | None:
    """
    Submit a precomputed SHA-256 digest to the OpenTimestamps calendar.
    Returns the .ots proof bytes, or None on failure.
    """
    try:
        import opentimestamps.calendar as calendar_mod
        from opentimestamps.core.timestamp import Timestamp
        from opentimestamps.core.op import OpSHA256

        ts = Timestamp(content_hash)

        # Submit to public OTS calendars
        calendar_urls = [
            "https://alice.btc.calendar.opentimestamps.org",
            "https://bob.btc.calendar.opentimestamps.org",
            "https://finney.calendar.eternitywall.com",
        ]

        for url in calendar_urls:
            try:
                cal = calendar_mod.RemoteCalendar(url)
                # RemoteCalendar.submit() takes the raw digest and returns a
                # Timestamp attesting to it — merge that into ours, don't pass ts in.
                remote_ts = cal.submit(content_hash)
                ts.merge(remote_ts)
                break
            except Exception as e:
                logger.warning("OTS calendar %s failed: %s", url, e)
                continue

        # Serialize the timestamp to bytes
        import io
        from opentimestamps.core.serialize import StreamSerializationContext

        buf = io.BytesIO()
        ctx = StreamSerializationContext(buf)
        ts.serialize(ctx)
        return buf.getvalue()

    except Exception as e:
        logger.error("OpenTimestamps submission failed: %s", e)
        return None


async def verify_proof(proof_bytes: bytes, content_hash: bytes) -> dict:
    """
    Verify an existing .ots proof against a file's precomputed SHA-256 digest.
    Returns {confirmed: bool, bitcoin_block: int | None, proof_bytes: bytes | None}.

    proof_bytes in the result is the re-serialized timestamp if the calendar
    gave us anything new (a fresh pending attestation, or the Bitcoin
    attestation itself) — callers should write it back to storage so the next
    run doesn't have to re-fetch the same calendar state. It's None when
    nothing changed (or on error), so callers can skip the write.
    """
    try:
        import io
        from opentimestamps.core.notary import PendingAttestation
        from opentimestamps.core.timestamp import Timestamp, BitcoinBlockHeaderAttestation
        from opentimestamps.core.serialize import StreamDeserializationContext, StreamSerializationContext
        from opentimestamps.calendar import RemoteCalendar

        buf = io.BytesIO(proof_bytes)
        ctx = StreamDeserializationContext(buf)
        ts = Timestamp.deserialize(ctx, content_hash)

        attestations_before = {a for _, a in ts.all_attestations()}

        # A calendar's PendingAttestation does NOT hang off ts directly — on
        # submission, calendars wrap the digest in their own nonce op
        # (OpAppend + OpSHA256) before attesting, so the attestation lives on
        # a nested sub-timestamp whose .msg is that nonced leaf, not our
        # content_hash. Walk the ops tree to find it (same way the real
        # `ots upgrade` CLI does) and query/merge at that sub-stamp — asking
        # the calendar about ts.msg itself 404s, it was never given that msg.
        def directly_verified(stamp):
            if stamp.attestations:
                yield stamp
            for sub_stamp in stamp.ops.values():
                yield from directly_verified(sub_stamp)

        for sub_stamp in directly_verified(ts):
            for attestation in list(sub_stamp.attestations):
                if not isinstance(attestation, PendingAttestation):
                    continue
                try:
                    cal = RemoteCalendar(attestation.uri)
                    remote_ts = cal.get_timestamp(sub_stamp.msg)
                    sub_stamp.merge(remote_ts)
                except Exception as e:
                    logger.warning("OTS calendar %s failed: %s", attestation.uri, e)

        attestations_after = {a for _, a in ts.all_attestations()}
        new_proof_bytes = None
        if attestations_after != attestations_before:
            out = io.BytesIO()
            ts.serialize(StreamSerializationContext(out))
            new_proof_bytes = out.getvalue()

        # Check if timestamp has Bitcoin attestation
        for attestation in attestations_after:
            if isinstance(attestation, BitcoinBlockHeaderAttestation):
                return {
                    "confirmed": True,
                    "bitcoin_block": attestation.height,
                    "proof_bytes": new_proof_bytes,
                }

        return {"confirmed": False, "bitcoin_block": None, "proof_bytes": new_proof_bytes}

    except Exception as e:
        logger.error("OTS verification failed: %s", e)
        return {"confirmed": False, "bitcoin_block": None, "proof_bytes": None}


# ── Public proof file (1.34) ─────────────────────────────────────────────────
#
# media.bitcoin_proof holds a bare serialized OTS *Timestamp* rooted at the
# file's SHA-256 (what submit_hash/verify_proof write). The standard detached
# `.ots` file that `ots verify` reads is that same Timestamp behind a header:
# magic + version + the file-hash op (sha256) + the 32-byte digest. So the
# stored bytes plus media.original_hash are all we need — nothing re-fetched.


def detached_ots(proof_bytes: bytes | None, original_hash_hex: str | None) -> bytes | None:
    """Build a standard detached `.ots` file from a stored proof.

    Returns None — never a half-valid file — unless the stored bytes parse
    completely as a Timestamp for that digest AND carry a Bitcoin block-header
    attestation (a pending-only proof would fail `ots verify`).
    """
    if not proof_bytes or not original_hash_hex:
        return None
    try:
        from opentimestamps.core.notary import BitcoinBlockHeaderAttestation
        from opentimestamps.core.op import OpSHA256
        from opentimestamps.core.serialize import (
            StreamDeserializationContext,
            StreamSerializationContext,
        )
        from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp

        digest = bytes.fromhex(original_hash_hex)
        if len(digest) != 32:
            return None
        buf = io.BytesIO(proof_bytes)
        ts = Timestamp.deserialize(StreamDeserializationContext(buf), digest)
        if buf.read(1):  # trailing garbage: not the proof we think it is
            return None
        if not any(isinstance(a, BitcoinBlockHeaderAttestation) for _, a in ts.all_attestations()):
            return None
        out = io.BytesIO()
        DetachedTimestampFile(OpSHA256(), ts).serialize(StreamSerializationContext(out))
        return out.getvalue()
    except Exception as e:
        logger.warning("Stored OTS proof could not be packaged: %s", e)
        return None


def ots_proof_url(media) -> str | None:
    """The one place a public `.ots` link is built (businesses /proof, media /verify).

    None — not a URL that would 404 — unless the row is Bitcoin-confirmed and
    its stored proof actually packages into a valid file (same check the
    serving route makes; parsing ~1 KB is cheap next to the DB read).
    """
    if not media.bitcoin_confirmed or detached_ots(media.bitcoin_proof, media.original_hash) is None:
        return None
    return f"{settings.api_url}/api/v1/media/{media.id}/proof.ots"
