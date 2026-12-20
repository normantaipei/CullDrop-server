# Culldrop Server

Self-hosted server and client gallery for the [Culldrop](https://normantaipei.github.io/CullDrop-server/) iOS app.

**English** · [繁體中文](README.zh-Hant.md) · [日本語](README.ja.md)

One server holds many albums. The app manages them with a device token, and your clients view and download photos from a share link, with no account or token. The app works without a server; you only need one for gallery links and off-device storage.

## Install

Debian or Ubuntu, as root. It prints the server URL and device token at the end.

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/install.sh | bash
```

Enter both in the app under **Settings → Server**. Include `http://` or `https://` in the URL.

Running it again updates the program. Your tokens and photos are not touched.

### Proxmox

On the Proxmox host, this creates an LXC and installs into it. The default disk is 200 GB, and photos are stored there.

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/install-lxc.sh | CT_DISK_GB=200 bash
```

For a fixed IP, add `CT_NET=name=eth0,bridge=vmbr0,ip=192.168.1.50/24,gw=192.168.1.1`.

### Docker

```bash
git clone https://github.com/normantaipei/CullDrop-server.git && cd CullDrop-server
CULLDROP_DEVICE_TOKENS="iphone:$(openssl rand -hex 24)" docker compose -f deploy/docker-compose.yml up -d
```

### Manual

```bash
cd server
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
CULLDROP_DEVICE_TOKENS="iphone:$(openssl rand -hex 24)" CULLDROP_DATA=./data \
  .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Access from outside your network

Share links need a public address, and iOS only allows `https://` outside your local network. Put a reverse proxy such as Caddy or Nginx in front of port 8000, then install with:

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/install.sh | CULLDROP_PUBLIC_URL=https://photos.example.com CULLDROP_TRUSTED_PROXIES=192.168.1.10 bash
```

`CULLDROP_TRUSTED_PROXIES` is your proxy's IP, so login blocking sees the real source address.

## NAS backup

Received files are copied to `<NAS>/<album>/<original filename>`, with ratings and tags written to the JPG and to a `.xmp` file beside each RAW. The app deletes its local copy only after the NAS has the file. Deleting in the app does not touch the NAS.

On a Proxmox host, this mounts SMB on the host and binds it into the LXC. It asks for the NAS password.

```bash
curl -fsSL https://raw.githubusercontent.com/normantaipei/CullDrop-server/main/deploy/setup-nas.sh | NAS_SHARE=//192.168.1.10/share/photos NAS_USER=photos bash
```

On other systems, mount the share yourself, create an empty `.culldrop-nas` file in it, and set `CULLDROP_NAS_DIR`.

## Face retouch

For group photos where everyone wants to tune their own face. It is off by default, because anyone with a share link can use it. Turn it on with `CULLDROP_RETOUCH=1`.

- **Pick a face.** Open a photo in the gallery, choose Retouch, and tap a face. If a face is missed, add it by hand.
- **Adjust it.** Sliders come in nine groups. Face shape: face size, face width, V shape, cheekbones, jaw, chin length and width, temples, forehead height and width. Head and neck: head size, neck width. Eyes and brows: eye size, height, width, distance, position and corners, brow height. Nose: size, width, bridge, length, tip. Mouth: size, width, upper and lower lip, philtrum length and width, corners. Skin: smoothing, blemishes, even tone, shine, dark circles, smile lines. Skin tone: brightness, warmth, tint (green–magenta), rosiness, plus matching the body's skin to the face and brightening body skin. Makeup: eye brightening, teeth whitening, lip color, blush. Body: overall slimming, shoulder width, arms, bust, waist, hips, thighs, calves, leg length. Sliders for parts that are not visible in the photo, such as legs in a half-length shot, are disabled. Outline sliders (jaw, chin, temples, eyelids, lip edges) move the whole edge along its line, so one stretch of contour shifts evenly instead of bulging around single points.
- **Start from a look.** One-tap looks set a whole group of sliders at once, with a strength slider. You can copy one face's values and paste them onto a face in another photo, or apply them to every face in the photo. Copied values stay in that browser. Undo and redo step through your edits, and Revert to last save drops a face's unsaved changes.
- **Save a record.** Each save adds a record with your name, like a commit. The next person continues from there. Edits to different faces merge by themselves. If two people change the same face, the second one chooses which to keep.
- **Go back any time.** The history shows who changed what. You can view or restore any record, or the original.

The original file is never changed. The gallery shows the retouched version, and downloads include it as `<name>_retouch.jpg` at full size. RAW files and the NAS copy are not retouched.

Faces are found in the visitor's browser with MediaPipe, so photos are not sent to a third party. Retouch in the Culldrop app uses the same models and the same code, loaded from this server inside the app, so the app and the gallery find the same positions and can continue each other's edits. The server downloads the model files (about 19 MB) from jsDelivr and Google the first time someone opens Retouch, and checks them against fixed SHA-256 values. Two more models are fetched only when first needed: one that finds exposed skin for the body skin sliders (16 MB), and a pose model (9 MB) for the neck slider and the Body group. Body adjustments follow the skeleton: they pull both sides of an arm, leg or the torso toward the bone without changing its length, and leg length raises the waistline. The neck itself is taken from the visible skin under the face; the pose only tells which way it runs, from head to shoulders, and stands in when the neck is covered. The server needs internet access for that one download.

## Download settings

When a client downloads from the gallery (one photo, Save to Photos, or All JPG), a panel lets them pick the size (full size or **FB optimized**: 2048 px on the long edge, so Facebook doesn't shrink it again), an aspect ratio (4:5, 1:1, 2:3, 9:16, cropped from the center) and a camera-info frame, with a preview. It's the same as Export in the Culldrop app. With nothing chosen, the original file is downloaded as before. The frame text uses the DejaVu font, which the install script and the Docker image install.

## Language

The gallery follows the visitor's browser language (English, 繁體中文, 日本語), and `?lang=ja` forces one. Installer messages follow `CULLDROP_LANG` or your system language, and the installer saves it as the server default for link previews.

## Settings

Set these in `/etc/culldrop.env`, then run `systemctl restart culldrop`.

| Variable | Purpose | Default |
|---|---|---|
| `CULLDROP_DEVICE_TOKENS` | `name:token` pairs, comma separated | Required |
| `CULLDROP_DATA` | Data directory | `./data` |
| `CULLDROP_PUBLIC_URL` | Public URL, used for link previews | |
| `CULLDROP_LANG` | Language when a request has none: `en`, `ja`, `zh-Hant` | `zh-Hant` |
| `CULLDROP_SITE_NAME` | Gallery title suffix | Depends on language |
| `CULLDROP_MIN_FREE_GB` | Stop accepting uploads below this free space | `2` |
| `CULLDROP_MAX_INFLIGHT` | Simultaneous uploads per device | `4` |
| `CULLDROP_DEVICE_NETS` | Networks allowed to use device APIs | Any |
| `CULLDROP_TRUSTED_PROXIES` | Reverse proxy IPs or CIDRs | |
| `CULLDROP_NAS_DIR` | NAS backup directory | |
| `CULLDROP_RETOUCH` | Set to `1` to turn on face retouch in the gallery | Off |

## Your responsibility

You run this server, so you are responsible for the photos on it, including the people in them. The developer has no access to your server. Anyone with a share link can view that album, so keep the links private and stop sharing when a job is done.

## Help

Email csps40608a@gmail.com or open an [issue](https://github.com/normantaipei/CullDrop-server/issues). Remove tokens and private URLs from anything you post.

## License

[PolyForm Noncommercial 1.0.0](LICENSE) with an added permission for photographers. You can use it for personal projects and for your own photography work, including paid client work. You may not resell it or offer it to others as a hosted service or other commercial product. For other commercial use, email csps40608a@gmail.com.
