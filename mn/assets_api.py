"""Same-origin image asset upload/serve. Mounted by workspace_api behind local-only guards.

Upload is a bounded raw request body whose Content-Type must be image/png,
image/jpeg or image/webp and must match the decoded content. No multipart,
file paths or remote URLs are accepted.
"""
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from . import assets, db

router = APIRouter(prefix='/api/assets', tags=['assets'])


@router.post('')
async def upload(request: Request, filename: str | None = Query(default=None, max_length=200)):
    declared = (request.headers.get('content-type') or '').split(';')[0].strip().lower()
    if declared not in assets.MIMES:
        raise HTTPException(415, 'Only PNG, JPEG and WebP uploads are supported')
    length = request.headers.get('content-length')
    if length is not None and (not length.isdigit() or int(length) > assets.MAX_BYTES):
        raise HTTPException(413, 'Image exceeds 10 MB')
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > assets.MAX_BYTES:
            raise HTTPException(413, 'Image exceeds 10 MB')
    try:
        with db.connect() as con:
            con.execute('begin immediate')
            row = assets.store(con, bytes(data), declared, filename)
    except assets.Rejected as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(500, 'Asset storage unavailable') from exc
    return {key: row[key] for key in ('id', 'mime', 'width', 'height', 'bytes', 'filename', 'created_at')}


@router.get('/{asset_id}')
def serve(asset_id: str):
    # Invalid and unknown ids are indistinguishable 404s; the id never forms a path.
    try:
        with db.connect() as con:
            row, data = assets.read(con, asset_id)
    except KeyError as exc:
        raise HTTPException(404, 'Asset not found') from exc
    except (ValueError, OSError) as exc:
        raise HTTPException(404, 'Asset unavailable') from exc
    name = f"{row['id']}.{assets.MIMES[row['mime']]}"
    return Response(data, media_type=row['mime'], headers={
        'X-Content-Type-Options': 'nosniff', 'Cache-Control': 'private, max-age=31536000, immutable',
        'Content-Disposition': f'inline; filename="{name}"',
        'Content-Security-Policy': "default-src 'none'; sandbox"})
