import argparse
import asyncio
import getpass
import os
import re
import sys

from .errors import Error, MfaCodeInvalidError
from .portal import Portal
from .server import FAM_URL

CODE_ATTEMPTS = 3

def _credentials(username_flag: str | None) -> tuple[str, str]:
  """The CPF and password to sign in with: the flag or environment when given, otherwise asked for (the password is never echoed)."""
  username = username_flag or os.getenv("FAM_USERNAME") or input("CPF: ")
  password = os.getenv("FAM_PASSWORD") or getpass.getpass("Password: ")
  return re.sub(r"\D", "", username), password

async def _trust_device(username: str, password: str) -> None:
  portal = Portal(FAM_URL, username, password)
  try:
    if not await portal.request_mfa():
      print("This device is already trusted by the portal; nothing to do.")
      return

    print("The portal e-mailed a 6-digit verification code to the student's institutional address.")
    for attempt in range(CODE_ATTEMPTS):
      try:
        await portal.submit_mfa(input("Code: ").strip())
        break
      except MfaCodeInvalidError:
        if attempt == CODE_ATTEMPTS - 1:
          raise
        print("The portal did not accept that code, try again.")

    print("Done. This device is trusted for 30 days; the MCP server will sign in without asking again.")
  finally:
    await portal.close()

def trust_device(arguments: list[str]) -> None:
  """`fam-mcp mfa`: answer the portal's e-mailed verification code once, so the server can sign in on its own afterwards."""
  parser = argparse.ArgumentParser(prog="fam-mcp mfa", description="Trust this device with the portal's e-mailed verification code. Asks for whatever FAM_USERNAME / FAM_PASSWORD do not provide.")
  parser.add_argument("--username", metavar="CPF", help="your CPF (not secret); the password is only ever read from FAM_PASSWORD or a hidden prompt")
  options = parser.parse_args(arguments)

  try:
    asyncio.run(_trust_device(*_credentials(options.username)))
  except Error as error:
    sys.exit(f"{error}")
  except (KeyboardInterrupt, EOFError):
    sys.exit(130)
