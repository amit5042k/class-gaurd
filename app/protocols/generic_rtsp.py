import logging
import time
from typing import Tuple

from app.core.stream_manager import open_capture

logger = logging.getLogger(__name__)


class RTSPProbe:
    """Open a stream once to check it works and read its basic properties."""

    def __init__(self, rtsp_url: str):
        self.rtsp_url = rtsp_url

    def test_connection(self) -> Tuple[bool, str]:
        if self.rtsp_url.startswith("rtsp"):
            from app.protocols.rtsp_diag import OK, describe
            kind, msg = describe(self.rtsp_url)
            if kind != OK:
                return False, msg
            # The device offers the stream; now check a picture really arrives,
            # with the decoders Live View uses.
            time.sleep(1.0)
            detail = ""
            for transport, backend in self._ways():
                ok, detail = self._read_one(transport, backend)
                if ok:
                    return True, detail + (" (over UDP: set RTSP transport to Auto or UDP)"
                                           if transport == "udp" else "")
            return False, detail
        return self._read_one("tcp")

    @staticmethod
    def _ways():
        """(transport, decoder) in the order worth trying."""
        from app.core.av_capture import AVAILABLE
        return ([("tcp", "rtp")] if AVAILABLE else []) + [("tcp", "opencv"), ("udp", "opencv")]

    def _read_one(self, transport: str, backend: str = "opencv") -> Tuple[bool, str]:
        cap = open_capture(self.rtsp_url, transport, backend)
        try:
            if not cap.isOpened():
                return False, "Could not open the stream (check IP, port, login and path)."
            ok, frame = cap.read()
            if getattr(cap, "encrypted", False):
                from app.protocols.rtsp_diag import ENCRYPTED_MSG
                return False, ENCRYPTED_MSG
            if not ok or frame is None:
                return False, "Connected, but no video was received."
            return True, f"Receiving video: {frame.shape[1]}x{frame.shape[0]}"
        finally:
            cap.release()
