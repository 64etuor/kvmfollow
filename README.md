# KVMFollow

Press an Easy-Switch key on a Logitech keyboard. The mouse follows it to the same computer. On a shared display, a macOS node can also select the matching video input.

[한국어 안내](README.ko.md) · [Example configs](examples/) · [Contributing](CONTRIBUTING.md) · [MIT license](LICENSE)

KVMFollow runs a **node** on each computer and one **hub** on a reachable computer. The hub can share a machine with a node. The keyboard connects directly to its new host. That host announces its channel, and the computer holding the mouse sends a Logitech HID++ ChangeHost command. KVMFollow does not stream keystrokes, pointer movement or video.

| Feature | Requirements |
| --- | --- |
| Mouse follows keyboard | Compatible Logitech multi-host devices paired to matching channels on each computer |
| USB receiver | Supported Bolt or Unifying receiver on macOS, Windows or Linux |
| Direct Bluetooth | Linux only, with access to the device's hidraw interface |
| Monitor input | macOS with [m1ddc](https://github.com/waydabber/m1ddc) and a DDC/CI display that accepts commands on the inactive input |
| Display wake | macOS, Windows or Linux with GNOME Mutter. The computer must already be awake |
| Optional clipboard | Text and PNG on macOS, Windows or Linux with GTK 3 and a graphical session. Copied files on macOS and Windows |

## Try it on two computers

**Use a trusted, private network.** The protocol sends the shared token and messages over plain TCP. Use an encrypted private tunnel between machines and restrict access to the hub. Never expose the port to the public internet. Clipboard sharing is off by default.

### 1. Install on each machine

Use Python 3.9 or newer in a virtual environment. From a checkout, run

```sh
python -m pip install .
kvmfollow --help
kvmfollow devices
```

The last command lists slots and hexadecimal IDs on the first supported USB receiver. It requests device notifications and does not switch channels. Wake one device at a time to identify it. Use the reported **paired device IDs**, not the USB receiver's product ID. For direct Linux Bluetooth use the Logitech product IDs in the relevant hidraw device's `uevent` file.

- **macOS** — Allow the interpreter to access input devices if prompted.
- **Windows** — Install with `python -m pip install ".[images]"` for bitmap conversion in apps that do not accept PNG directly.
- **Linux** — Grant the user read/write access to the relevant hidraw devices. Bluetooth detection can use python3-dbus. Clipboard support needs PyGObject and GTK 3 visible to the same Python interpreter. GNOME Wayland needs the XWayland clipboard bridge.

### 2. Configure one hub

Copy [hub.example.json](examples/hub.example.json) to `~/.config/kvmfollow/hub.json`. The example binds to loopback. For multiple computers, replace the host with the hub's private IPv4 address. Generate a shared token once.

```sh
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Replace `CHANGE_ME` on every machine with that same value, or set `KVMFOLLOW_TOKEN` in each process environment. Keep the files private. The environment variable takes precedence.

```sh
kvmfollow check hub
kvmfollow hub
```

### 3. Configure each node

Copy [node.example.json](examples/node.example.json) to `~/.config/kvmfollow/node.json`. Set the hub address, token and both device IDs. Use a unique name and the keyboard channel paired to that computer. Match the mouse pairing to the same number.

| Example node | Keyboard and mouse channel | Monitor input, if configured |
| --- | --- | --- |
| laptop | 1 | USB-C |
| desktop | 2 | HDMI 1 |
| spare | 3 | Leave unchanged |

```sh
kvmfollow check node
kvmfollow status
kvmfollow node
```

Keep the hub and nodes running. Press a keyboard channel key. Look for keyboard arrival on the destination and mouse departure on the source, then check the destination mouse. To use another config location, append `--config PATH` to the command. On Windows, `~` denotes your user profile.

## Optional features

**Monitor switching.** Add this object under the `monitor` key on just one macOS node. Use `m1ddc display list detailed` to find the serial. Check the input values on your own monitor. A channel omitted from `inputs` leaves the display alone.

```json
{
  "command": "/opt/homebrew/bin/m1ddc",
  "serial": "YOUR_DISPLAY_SERIAL",
  "inputs": {"1": 27, "2": 17}
}
```

**Display wake.** Set `wake_display` to `false` to disable wake requests. Waking the display does not unlock the session or wake a suspended computer.

**Clipboard.** Set `clipboard` to `true` only on participating nodes. Every opted-in peer can receive copied data, including sensitive text. Do not rely on password-manager detection. Text is limited to 1,000,000 UTF-8 bytes and PNG to 16,000,000 bytes. Disconnected peers do not receive a replay. Files copied in Finder or Explorer are shared with their contents, up to 100 files and 16,000,000 bytes in total. Folders are not shared. Received files are stored in `~/.cache/kvmfollow/files`, where only the latest two batches are kept. On macOS and Windows, received images and files are dropped after 10 minutes: the clipboard is cleared if it still holds them, and the stored files are deleted about a minute later. Set `clipboard_expire_minutes` to change this, or to `0` to keep them. Text and anything copied locally are never dropped. On macOS, pasting into a text field or terminal that does not accept files inserts their paths. File sharing needs the updated version on the hub and on both nodes. On macOS, the interpreter may need permission to read folders such as Documents and Downloads. A locked clipboard may hold the latest item until it becomes writable.

## Troubleshooting

- **Keyboard switches alone.** Check that each node name is unique, channels match, and the hub sees both connections. Use `kvmfollow status` to inspect the local receiver. The optional `kvmfollow switch 2` command actually moves the keyboard.
- **Screen switches back.** Check the destination's video signal, DDC/CI and monitor auto-select settings. Keep the physical input selector accessible during setup.
- **A machine stops responding.** The hub gives each connection its own eight-message queue and a write deadline of five seconds plus one second per megabyte. Only the latest unsent clipboard update waits in the queue. Control messages keep their order. Copies travel on a second connection, listed as `NAME clipboard`, so a large one does not delay a switch. A full queue or stalled write disconnects that peer. A replacement connection takes over the same node name.
- **Logs.** Append `--log-file PATH` to a node or hub command. Logs include node names, addresses and clipboard sizes. Redact identifying metadata before sharing logs.

For an existing single-file installation, see [migration notes](CONTRIBUTING.md#migration).
