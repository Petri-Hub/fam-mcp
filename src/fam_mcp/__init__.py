import sys

from .server import validate, serve
from . import tools  # registers the tools

def main() -> None:
  if sys.argv[1:2] == ["mfa"]:
    from .mfa import trust_device
    return trust_device(sys.argv[2:])

  validate()
  serve()
