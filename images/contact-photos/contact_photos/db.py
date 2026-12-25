"""What Immich knows about faces, read straight from its database: the API does not expose it.

Needs SELECT on the columns named here and nothing else.
"""
import psycopg
from psycopg.rows import dict_row

from .crop import Box

PEOPLE = """select "personGroupId"::text id, "ownerId"::text owner, name, "birthDate" birth
from person where "personGroupId" = any(%s::uuid[])"""

# Large, whole faces in the owner's own timeline photos; the best of each day first, newest day first.
FACES = """with f as (
  select f.id::text id, a.id::text asset, (a."localDateTime" at time zone 'UTC')::date taken,
         f."boundingBoxX1" x1, f."boundingBoxY1" y1, f."boundingBoxX2" x2, f."boundingBoxY2" y2, f."imageWidth" w, f."imageHeight" h,
         least(f."boundingBoxX2" - f."boundingBoxX1", f."boundingBoxY2" - f."boundingBoxY1")::float8
           / greatest(f."imageWidth", f."imageHeight") * greatest(a.width, a.height) px
  from asset_face f join asset a on a.id = f."assetId"
  where f."personGroupId" = %(person)s and f."deletedAt" is null and f."isVisible" and f."imageWidth" > 0 and f."imageHeight" > 0
    and a."ownerId" = %(owner)s and a.type = 'IMAGE' and a."deletedAt" is null and a.visibility = 'timeline' and not a."isEdited"
    and a."localDateTime" >= %(since)s and a."localDateTime" < %(until)s::date + 1)
select * from (
  select *, row_number() over (partition by taken order by least(px, 900) desc, px desc, id) day_rank from f
  where px >= 400 and x1 > w * 0.01 and y1 > h * 0.01 and x2 < w * 0.99 and y2 < h * 0.99) r
order by day_rank, taken desc, id"""

VALID = """select exists (select from asset_face f join asset a on a.id = f."assetId"
  where f.id = %s and f."personGroupId" = %s and f."deletedAt" is null and f."isVisible"
    and a."ownerId" = %s and a."deletedAt" is null and a.visibility = 'timeline')"""

# For each face: whose are the most similar faces within 30 days, leaving out the same day? Compared at most with as many faces
# as this person has there, so a person with few photos is not outvoted. Fewer than 3 say nothing. The casts to text and the
# "+ 0" keep Postgres from using the approximate vector index.
IDENTITY = """with q as materialized (
  select f.id, a."localDateTime" ts, s.embedding e
  from asset_face f join asset a on a.id = f."assetId" join face_search s on s."faceId" = f.id where f.id = any(%(faces)s::uuid[])),
d as materialized (
  select q.id, f."personGroupId" = %(person)s own, s.embedding <=> q.e dist
  from q join asset a on a."localDateTime" between q.ts - interval '30 days' and q.ts + interval '30 days'
      and a."localDateTime"::date <> q.ts::date and a."deletedAt" is null and a."ownerId" = %(owner)s
    join asset_face f on f."assetId" = a.id and f."deletedAt" is null
    join person p on p."personGroupId" = f."personGroupId" and p."ownerId" = a."ownerId" and p.name <> ''
    join face_search s on s."faceId" = f.id),
k as (
  select *, row_number() over (partition by id order by dist + 0) n, least(25, count(*) filter (where own) over (partition by id)) top from d)
select id::text id, avg(own::int)::float8 share from k where n <= top and top >= 3 group by id"""


class Library:
    def __init__(self, **connection):
        # autocommit: measuring takes minutes, and an open transaction would hold back Immich's vacuum.
        self._db = psycopg.connect(autocommit=True, row_factory=dict_row, connect_timeout=15, application_name="contact-photos",
                                   options="-c default_transaction_read_only=on -c statement_timeout=55s -c timezone=UTC", **connection)

    def people(self, ids):
        return {row.pop("id"): row for row in self._db.execute(PEOPLE, [list(ids)])}

    def faces(self, person, owner, since, until):
        rows = self._db.execute(FACES, {"person": person, "owner": owner, "since": since, "until": until})
        return [{"id": r["id"], "asset": r["asset"], "taken": r["taken"], "box": Box(*(r[k] for k in ("x1", "y1", "x2", "y2", "w", "h")))}
                for r in rows]

    def is_valid(self, face_id, person, owner):
        return self._db.execute(VALID, [face_id, person, owner]).fetchone()["exists"]

    def identity(self, person, owner, face_ids):
        """{face: share of its most similar faces that are this person}; faces with too little to compare are left out."""
        rows = self._db.execute(IDENTITY, {"faces": list(face_ids), "person": person, "owner": owner})
        return {r["id"]: r["share"] for r in rows}
