from typing import Annotated

from pathlib import Path
from pydantic import Field
from urllib.parse import parse_qs, unquote, urlparse

from ..data import ActivityMaterialFile
from ..errors import InvalidArgumentsError, PortalNotFoundError
from ..server import mcp, portal, READ_ONLY
from .get_activity import fetch_activity_page, is_external, parse_materials

import mimetypes
import re

CACHE_DIR = Path.home() / ".cache" / "fam-mcp"

def _filename(url: str, content_disposition: str) -> str:
  """The portal serves every file through /arquivo.php?c=<path>: take the name from Content-Disposition, else from the end of the c parameter."""
  named = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', content_disposition)
  parsed = urlparse(url)
  raw = unquote(named.group(1)) if named else Path((parse_qs(parsed.query).get("c") or [parsed.path])[0]).name
  return Path(raw).name or "material"

@mcp.tool(title="Download assignment material", tags={"assignments"}, annotations=READ_ONLY)
async def download_activity_material(
  activity_id: Annotated[str, Field(pattern=r"^\d+$", description="The activity id from list_activities, e.g. '10001'")],
  material_index: Annotated[int, Field(ge=1, description="1-based position of the file in get_activity().materials")]
) -> ActivityMaterialFile:
  """Download one file the teacher attached to an assignment (instructions PDF, DOCX template...) and return where it was saved.

  Use get_activity first to see the list of materials and their indexes."""

  materials = parse_materials(await fetch_activity_page(activity_id))

  if material_index > len(materials):
    raise PortalNotFoundError(f"The activity has {len(materials)} material(s); material_index must be between 1 and {len(materials)}." if materials else "The activity has no materials.")

  title, _, url = materials[material_index - 1]

  if is_external(url):
    raise InvalidArgumentsError(f"Material {material_index} is an external link, not a file. Open it directly: {url}")

  # The file lives on the portal host and is only served with a portal Referer (otherwise 302 to the login page).
  headers = {"Referer": portal.absolute("pg_portal.php")}
  response = await portal.get(url, headers=headers)

  # /arquivo.php answers 302 to the stored file, which is on the portal host too.
  if response.is_redirect and portal.owns(location := response.headers.get("location", "")):
    response = await portal.get(location, headers=headers)

  if response.status_code != 200:
    raise PortalNotFoundError(f"The portal did not serve the file (HTTP {response.status_code}).")

  filename = _filename(url, response.headers.get("content-disposition", ""))
  target = CACHE_DIR / activity_id
  target.mkdir(parents=True, exist_ok=True)
  (target / filename).write_bytes(response.content)

  mime_type = response.headers.get("content-type", "").split(";")[0] or mimetypes.guess_type(filename)[0] or "application/octet-stream"
  return ActivityMaterialFile(filename=filename, title=title, mime_type=mime_type, size_bytes=len(response.content), saved_to=str(target / filename))
