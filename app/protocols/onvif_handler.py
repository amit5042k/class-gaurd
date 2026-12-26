import logging
from typing import Optional, List, Dict

from app.protocols.onvif_config import OnvifConfig

logger = logging.getLogger(__name__)


class ONVIFHandler:
    """Stream address, profiles and make of an ONVIF device. (The onvif package can't be
    used for this: its WSDL files are missing in the installed app, and it logs in with
    this PC's time, which devices with a wrong clock refuse.)"""

    def __init__(self, host: str, port: int, username: str, password: str):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.camera = None
        self.error = ""                 # why connect() failed, in plain words

    def connect(self) -> bool:
        try:
            self.camera = OnvifConfig({"host": self.host, "http_port": self.port,
                                       "username": self.username, "password": self.password})
            self.camera.profiles()      # finds the services and logs in
            return True
        except Exception as e:
            self.error = str(e)
            logger.error("ONVIF connect failed %s:%s: %s", self.host, self.port, e)
            return False

    def get_stream_uri(self, profile_index: int = 0) -> Optional[str]:
        try:
            uri = self.camera.stream_address(self.camera.profiles()[profile_index]["token"])
            if uri and "@" not in uri and self.username:
                from app.config import _escape        # '@', ':', '/', '#' in passwords
                uri = uri.replace("rtsp://", f"rtsp://{_escape(self.username)}:"
                                             f"{_escape(self.password)}@", 1)
            return uri or None
        except Exception as e:
            logger.error("get_stream_uri: %s", e)
            return None

    def get_device_info(self) -> Dict:
        try:
            return self.camera.information()
        except Exception as e:
            logger.error("get_device_info: %s", e)
            return {}

    def get_profiles(self) -> List[Dict]:
        try:
            return [{k: p[k] for k in ("token", "name", "width", "height")}
                    for p in self.camera.profiles()]
        except Exception as e:
            logger.error("get_profiles: %s", e)
            return []

    @staticmethod
    def discover(timeout: int = 5) -> List[Dict]:
        try:
            from wsdiscovery import WSDiscovery
            wsd = WSDiscovery()
            wsd.start()
            services = wsd.searchServices(timeout=timeout)
            cameras = []
            for svc in services:
                xaddrs = svc.getXAddrs()
                if xaddrs:
                    cameras.append({"url": xaddrs[0], "types": str(svc.getTypes())})
            wsd.stop()
            return cameras
        except Exception as e:
            logger.error("ONVIF discovery: %s", e)
            return []
