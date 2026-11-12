# Phone sync

AudioCrate shares this computer's songs and videos with AudioCrate on a phone over the home network, and takes back the
playlists and the listening the phone did. Switch it on in **File, Sync with a phone**. Nothing is sent outside your network:
only addresses of the home network (private, loopback, link-local and Tailscale ranges) are answered, and only phones that
were paired.

## Pairing

1. On the computer: File, Sync with a phone, switch sharing on, press **Show a pairing code**.
2. On the phone: Settings, Connections, **Add a computer**. The phone finds the computer by itself (a UDP broadcast on port
   8745), tap it, and type the six digits. A code lasts two minutes, works once, and five wrong tries end it.
3. The phone is listed under *Paired phones*. **Remove** forgets it: its token stops working at once.

A firewall has to let the phone reach TCP and UDP port 8745 from the home network. The sync window offers an "Allow phones on my network" button when it detects ufw, firewalld or Windows Firewall, and asks for the password the usual way (polkit on Linux, the UAC prompt on Windows). By hand, with ufw: `sudo ufw allow from 192.168.0.0/16 to any port 8745`. The Arch package also installs a ufw profile and a firewalld service called audiocrate.
If the port is taken, the next free one up to 8754 is used and the
phone is told which in the answer to its broadcast. A phone that cannot find the computer can be given its address by hand
(`http://<address>:<port>`).

## What goes both ways

* **Library**: the folders of the library and every file in a playlist tab, songs and videos, with their tags and covers.
  The phone streams them (a file can be read in parts) or keeps them for offline.
* **Playlists**: the computer's tabs go to the phone. The playlists made on the phone that hold songs from this computer
  come here, one tab for each, named *Playlist (Phone name)*. Each playlist is edited where it was made; a tab that mirrors
  a phone's list is rewritten when the phone sends it again.
* **Listening**: what the phone played of this library is added to the listening statistics, when those are on.
* **Updates**: the phone holds a request open while it is in front, and hears of a new song or playlist within seconds.

## The API (version 2)

For other programs that want to speak it. HTTP, JSON, UTF-8. Every route but `/health` and `/pair` needs HTTP Basic with the
device id as the user and the token as the password, both from `/pair`.

| Route | |
|---|---|
| `UDP <port> "AUDIOCRATE-SYNC?"` | Answered with `{"app":"audiocrate-sync","version":2,"name":"…","port":8745}` |
| `GET /health` | `{"app","version","name","tracks","generation"}`, no login |
| `POST /pair` | `{"code":"123456","device":"Pixel"}` gives `{"deviceId","token","name","version"}`; 403 for a wrong or spent code |
| `GET /index.json` | `{"version","generation","tracks":[{"id","path","title","artist","album","albumArtist","genre","year","trackNo","durationMs","format","size","mtime","art"}]}`; `Last-Modified`, and `If-Modified-Since` answers 304 |
| `GET /playlists.json` | `{"playlists":[{"name","sort","origin":"computer","tracks":[track ids]}]}`, same caching |
| `GET /files/<id>/<name>` | The file, with `Range` (206) and `Accept-Ranges`. Only ids of the index exist |
| `GET /art/<name>.jpg` | A cover, 512 px at most |
| `GET /wait?generation=N` | Held for up to 25 s, answers `{"generation":M}` as soon as `M > N` |
| `PUT /device/playlists` | `{"playlists":[{"id","name","tracks":[track ids]}]}` replaces the playlists this phone has here |
| `POST /device/plays` | `{"plays":[{"id","at":<unix ms>,"listenedMs","counted":true}]}`; `counted` makes it a play |

`generation` goes up whenever the index or the playlists change.

## Where things are kept

`phone_sync.json` in the config folder holds whether sharing is on, the port, the name phones see and the paired phones
(each token only as a SHA-256 hash). The index cache and covers are in the cache folder under `phone_sync`, and the
playlists of each phone below it, so they can be thrown away and made again.
