# Contributing

Use an isolated Python environment and install with `python -m pip install -e .`. Run the following from the repository root.

```sh
python -m unittest discover -v
ruff check .
ruff format --check .
```

The tests use socket pairs and simulated devices. They do not read your clipboard or switch hardware. For hardware reports, include the operating system, transport, affected channel, observed input and whether the destination mouse actually arrived. Omit tokens, serial numbers, private addresses, clipboard contents and raw configuration files.

## Code map

- `cli.py` and `config.py` validate settings before opening devices.
- `hub.py` owns connection replacement, queue limits and delivery. `network.py` maintains the client link.
- `node.py` coordinates arrivals. `follow.py` cancels obsolete device actions on a new channel.
- `devices.py` handles receiver and Bluetooth transports. `hidpp.py` handles ChangeHost reports.
- `clipboard/` isolates native APIs and the Linux session helper.

## Migration

Keep a copy of the working installation. The old single-file daemon used a different config path and defaulted to clipboard sharing. Copy its JSON files outside the checkout to `~/.config/kvmfollow/hub.json` and `~/.config/kvmfollow/node.json` as applicable. Set `transport` explicitly, especially for Linux Bluetooth, and opt in to `clipboard` on each participating node. Run both applicable check commands. Upgrade nodes before the hub. Older nodes do not advertise clipboard participation and the new hub will exclude them from sharing. Replace service commands with the installed executable and avoid running duplicate nodes.

## Clipboard memory regression

Run `python -m tools.memory_probe` from the checkout to simulate a peer that stops reading during eight 2 MB clipboard messages. It prints JSON and exits unsuccessfully if more than 2.1 MB remains queued or the traced peak exceeds 10.5 MB. The figures measure Python allocations in the isolated relay, excluding the interpreter, OS clipboard and image codecs.
