import json
import os

from pathlib import Path

STATE_DIR = Path(os.getenv("FAM_STATE_DIR") or Path.home() / ".local" / "state" / "fam-mcp")
DEVICE_FILE = STATE_DIR / "device.json"

# Cookies that only identify one request or one session; everything else the portal sets after a login is the "trusted device" mark.
_TRANSIENT = ("PHPSESSID", "AWSALB")

def is_device_cookie(name: str) -> bool:
  return not name.startswith(_TRANSIENT)

def load() -> dict[str, str]:
  """The trusted-device cookies saved by `fam-mcp mfa`; empty when the device was never trusted or the file is unreadable."""
  try:
    data = json.loads(DEVICE_FILE.read_text())
  except (OSError, ValueError):
    return {}
  return {str(name): str(value) for name, value in data.items()} if isinstance(data, dict) else {}

def save(cookies: dict[str, str]) -> None:
  """Write the cookies readable by the owner only: a trusted-device cookie skips the e-mailed code, so treat it like a credential."""
  if cookies == load():
    return
  STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
  temporary = DEVICE_FILE.with_suffix(".tmp")
  temporary.write_text(json.dumps(cookies))
  temporary.chmod(0o600)
  temporary.replace(DEVICE_FILE)
