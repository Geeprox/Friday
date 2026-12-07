"""Passive setup inventory. Reading this report never discovers or starts a service."""
import hashlib

from pydantic import BaseModel, ConfigDict, Field


class SetupConfiguration(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    miloco_url: str | None = Field(default=None, max_length=512)
    camera_service_url: str | None = Field(default=None, max_length=512)
    camera_id: str | None = Field(default=None, max_length=128)


def miloco_authorization(settings):
    """只在本机检查服务凭据。绑定米家账号的结果由家庭目录实际回读确认。"""
    from .miloco_protocol import MilocoError, service_token
    path = settings.miloco_config_path
    try:
        before = path.stat()
        service_token(path)
        after = path.stat()
        if (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
            raise MilocoError("miloco_invalid_credentials")
    except FileNotFoundError:
        return False, "login_required", None
    except (OSError, MilocoError):
        return False, "unavailable", None
    revision = hashlib.sha256(f"{settings.miloco_origin}/{after.st_ino}/{after.st_mtime_ns}".encode()).hexdigest()
    return True, "saved_record_available", revision


def setup_report(settings, health, *, camera_configured=False, desktop=False, control_enabled=False):
    config = settings.get_public()['config']
    return {
        'desktop': desktop,
        'miloco_url': settings.miloco_origin,
        'active_source': health.get('mode') or health.get('source'),
        'home_readable': health.get('transport') == 'online' and not health.get('simulated'),
        'simulated': health.get('simulated') is True,
        'camera_configured': camera_configured,
        'camera_service_url': config.get('camera_service_url'),
        'camera_id_configured': config.get('camera_id_configured', False),
        'camera_media_source': config.get('camera_media_source'),
        'control_enabled': control_enabled,
        'device_writes': 'unchanged',
    }
