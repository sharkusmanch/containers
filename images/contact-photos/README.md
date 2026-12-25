# contact-photos

Keeps the photos of CardDAV contacts good and current. For each linked person it picks a recent photo from
[Immich](https://immich.app) in which the face is sharp, turned to the camera, with open eyes, a smile and good light, crops it
to a 720 px square, and replaces the photo on the contact. Phones that sync the address book then show it. The same photo becomes
the person's cover in Immich. Named people without a contact get a cover too.

Made to run as a weekly job. Everything stays on your own servers: the face model
([MediaPipe Face Landmarker](https://ai.google.dev/edge/mediapipe/solutions/vision/face_landmarker)) runs inside the image.

## When a photo changes

- The current photo is past its age limit: 90 days for children under 5, 180 days up to 17, otherwise 365 (from the birth date in Immich); or
- another photo is clearly better (0.08 of 1) and the last change was at least 30 days ago.
- A photo needs a quality of 0.75. Without one, the contact stays as it is.
- A photo set by hand on a phone is kept for the whole age limit, and the one it replaced is not used again.
- To leave a contact out, remove it from `LINKS`.

## Covers in Immich

- Everyone named in the Immich account of the linked people gets a cover. It is the photo this job put on the contact. For people
  without a contact, or with a contact photo set by hand, it is picked by the same rules.
- When no recent photo is good enough, the cover comes from all their photos, with a quality from 0.65. A good recent one takes over later. Contacts never get
  photos past the age limit.
- Each cover is sent once. One picked by hand in Immich stays until these rules lead to another photo.

## Safety

- A card is written only if it is still the version that was read (`If-Match`), and is read back afterwards. If anything but the
  photo differs, the old card is put back and the run fails.
- The card as it was is saved in `DATA_DIR/cards/<UID>/` before every write.
- A write that was cut off is checked by the next run. Only one run at a time can use `DATA_DIR`.
- The database account needs only `SELECT` on the columns used in `contact_photos/db.py`; the Immich key only `asset.view`,
  `asset.download` and `person.update`.
- Contact pictures carry no location, camera data or comments.

## Usage

```bash
docker run --rm --env-file settings.env -v contact-photos:/data ghcr.io/sharkusmanch/containers/contact-photos:1.2.1 preview
```

| Command | What it does |
|---------|--------------|
| `preview` | Prints the photo a first run would pick for everyone. Writes nothing to contacts or Immich. |
| `run` | Updates contacts. A photo it did not set counts as set by hand. |
| `run --adopt` | Also replaces photos it did not set. Meant for the first run. |
| `--only PERSON_ID` | Limits either command to one person, for `run` also one without a contact; may be repeated. Run `preview` for everyone first: it shows what sharp and smiling mean for people with few photos. |

Exits with 1 when anything needs attention; the other contacts are still handled.

## Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `LINKS` | Yes | JSON list of `{"person": "<Immich person ID>", "contact": "<vCard UID>"}` |
| `IMMICH_API_URL` | Yes | For example `http://immich-server:2283/api` |
| `IMMICH_API_KEY` | Yes | Key with `asset.view`, `asset.download` and `person.update` |
| `PHOTO_URL` | Yes | Prefix of links to a photo, for example `https://immich.example.com/photos/` |
| `DB_HOST`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | Yes | Immich's PostgreSQL database |
| `DB_PORT` | No | Default 5432 |
| `DAV_URL` | Yes | The address book collection, with a trailing slash |
| `DAV_USER`, `DAV_PASSWORD` | Yes | Account that may change its contacts |
| `APPRISE_URL` | Yes | [Apprise API](https://github.com/caronc/apprise-api) address that receives one message per run with changes |
| `DATA_DIR` | Yes | Where measurements, choices and card backups are kept |

## Volumes

| Path | Description |
|------|-------------|
| `DATA_DIR` | Must persist. If it is lost, photos on contacts count as set by hand until their age limit passes. |

Written for Immich 4's database layout.
