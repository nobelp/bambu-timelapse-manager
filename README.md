# Bambu Timelapse Manager

Saves the timelapse videos of Bambu Lab printers and shows them in a web app. Runs as one
Docker container.

- Follows each printer (MQTT) and saves the timelapse when a print ends
- Files are named `<printname>_<dd-mm-yy>_<event>`, for example `benchy_26-11-26_completed.mp4`,
  in one folder per printer
- Web app: video library with search and filters, download one video or many as a ZIP,
  printer management, activity log, options, light and dark mode, English and Hebrew
- A video is deleted from the printer only if you turn that option on, and only after the
  download was checked

Based on the idea of [Yury-MonZon/timelapse_downloader](https://github.com/Yury-MonZon/timelapse_downloader).

## Start

```
docker compose up -d --build
```

Open <http://localhost:8080>. The first time, a setup wizard asks for:

1. **Account**: the admin user name and password
2. **Printers**: name, IP address and access code (both are on the printer screen, under
   Settings)
3. **Saving options**: which prints to save, keep or delete on the printer, convert or not

Data is kept in two folders next to `docker-compose.yml`:

| Folder | Content |
|---|---|
| `timelapse/` | The videos, one folder per printer |
| `data/` | The database (user, printers, options, activity), its key and thumbnails |

## Secrets

The printers' access codes and serial numbers, and the Telegram bot token, are stored
encrypted in the database. They are never sent to the browser and never written to the log.
To change a printer's name, IP address or access code, use **Edit** on the Printers page.

The encryption key is the file `data/secret.key`. Keep it with the database when you move or
back up the app; without it the access codes have to be typed in again. If you prefer to keep
the key outside the `data` folder, set `TLM_SECRET_KEY` in `docker-compose.yml` before the
first start. Anyone who has both the database and the key can read the secrets, because the
app itself needs them to connect to the printers.

## Internal storage

Newer printers can save timelapses to their internal storage, which their file service (FTPS)
does not show. On printers that have Bambu's own file channel (port 6000) the app also looks
there: the printer card shows how many videos are on USB and on internal storage, new prints
are saved from either place, and Import copies both. The app does not delete videos from the
internal storage. The same channel is the backup when FTPS does not answer.

## Options

The options in Settings are the flags of the command-line tool:

| Option in the app | Flag |
|---|---|
| Also save failed and cancelled prints | `--save-all-events` |
| Delete the video from the printer after it is saved | off = `--do-not-delete` |
| Convert the video with ffmpeg | off = `--no-make-streamable` |
| Use an NVIDIA GPU for the conversion | off = `--no-gpu` |
| Scale the video to 1920x1080 | `--upscale` |
| Frame-rate factor | `--speed` |
| Keep the video in the library after it was sent to Telegram | `--keep-after-upload` |
| Import the videos on the printer (Printers page) | `--all` |

Printers that already make small `.mp4` files (H2, X1 and P2 series) do not need the conversion.

## Command-line tool

The original command-line tool is still in the image and works without the web app. It reads
printers from a `config.json` file (see `config.json.example`). That file holds the access
codes in clear text, so the web app does not use it; create it only if you want the
command-line tool:

```
docker compose run --rm -v ./config.json:/config/config.json:ro timelapse python main.py --config /config/config.json --out /timelapse --last --do-not-delete
docker compose run --rm timelapse python main.py --help
```

## Development

```
pip install -r requirements.txt
uvicorn webapp:app --port 8080          # backend, serves frontend/dist if it was built
cd frontend && npm install && npm run dev   # UI with live reload, uses the backend on :8080
```

| File | Role |
|---|---|
| `ftp_client.py`, `tunnel_client.py`, `mqtt_watch.py`, `processing.py` | Printer file access (FTPS and port 6000), print events, ffmpeg and Telegram |
| `main.py` | Command-line tool and the watcher logic |
| `store.py`, `service.py`, `webapp.py` | Database, background watchers, REST API |
| `frontend/` | React UI |

## License

[MIT](LICENSE)

## Deleting videos from the internal storage

The printer card has a button "Delete saved videos from the printer". It works in three steps:

1. The app lists the internal storage of the printer and checks each video against the saved copy.
2. It shows how many videos would be deleted, and asks for confirmation with that exact number.
3. It deletes one video at a time. After each delete it lists the whole internal storage again and
   checks that exactly that video is gone and that no other file disappeared. If one did, the batch
   stops at once.

A video is never deleted if the printer did not send a checksum when it was saved, because then its
copy cannot be verified. Such videos stay on the printer.

Saved videos are named `<YYYYMMDD>_<print name>`, for example `20261223_tapio-c500.mp4`. The day comes
from the printer. A second video of the same print on the same day gets `_2`, `_3` and so on, in the order
of the printer's time. The exact time is kept in the JSON file next to the video. Existing files are never
overwritten.

On start, the app renames videos it saved earlier from the previous name form (`<print name>_<date time>`)
to the new form. It copies the database to `data/backup/` first, touches only videos that have a JSON file
written by the app, and updates the library and the record of saved copies to the new names.

With the option "Catch up missed recordings automatically" (on by default), the app checks the internal
storage once an hour and saves finished videos it has not saved yet. It never does this during a print,
and only for videos finished after the app first started, so a new install does not copy the whole
backlog.

A video is deleted only if all of these are true:

- the app saved it from this printer's internal storage,
- the printer still lists it with the same path and size,
- the saved copy is still in the videos folder, with the same size and the same MD5 checksum
  that the printer reported when the video was saved.

Videos on the USB storage are never deleted by this button. The automatic delete option
("Delete the video from the printer after it is saved") stays off by default.

## Files next to the videos

For every video the app saves, a JSON file with the same name is written next to it. It holds the
printer's name, the storage and path on the printer, the size, the MD5 checksum, the save time and,
when the printer reports them, the print name and the duration. It holds no serial number and no
access code.

## Shared folders

The videos folder may be shared with other programs. The app does not delete, rename or convert
any file it did not save itself. Leftover half-written files are only written to the log.
Removing a video from the library deletes the file only if the app saved it.

## Language

The web app starts in German. English and Hebrew are available with the buttons at the top.
