# stick2layout

Draw a stick diagram, check it against the schematic and generate a FreePDK45 layout.
The connections come from the drawing, transistor sizes from the CDL.

I plan to add support for other libraries. If there's a library or feature you'd like to see, [open an issue](https://github.com/wikto-100/stick2layout/issues).

## Install and run

You need Linux, Git and Python 3.11+ with `venv`.
On Ubuntu 24.04+, install the prerequisites with `sudo apt install git python3-venv libxcb-cursor0`.

```bash
git clone https://github.com/wikto-100/stick2layout.git
cd stick2layout
./run.sh
```

First launch can take a few minutes while `run.sh` installs the dependencies in `.venv`.
After that, just run `./run.sh` from the same folder. You can generate layouts without installing the FreePDK45 kit or Virtuoso.

To try it, open **File → Open Example → NAND2** and press **Ctrl+G**.

![Drawing a NAND2, setting the rail layer and generating the layout](docs/demo.gif)

## From sticks to Virtuoso

1. Import the CDL with **Ctrl+I**. If it has several cells, pick one. Opening `NAND2.stick.json` also picks up `NAND2.cdl` if no netlist is saved inside.
2. Draw PMOS on top, NMOS below and poly vertically through both. Route the metal. **P** puts a pin on the wire and suggests unused ports. **C** adds a contact, **I** a Via1. Just crossing two metal layers doesn't connect them.
3. **Ctrl+G** checks the circuit and generates the layout. Use **Ctrl+Enter** for a quick check on its own.
4. **Ctrl+E** saves a single SKILL script, e.g. `NAND2.il`.
5. Move the file to the machine running Virtuoso. Load it there and call the function with your FreePDK45 library name, e.g. `s2lCreate_NAND2("GatesLib")`.

Local checks use KLayout. Run Calibre DRC and LVS on the final cell.

## CLI

`build` writes `CELL.il`. Add `--all-outputs` for GDS, reports and extracted SPICE. Use `--optimize` to try all routing combinations.

```bash
./run.sh draw --example NAND2
./run.sh draw my_cell.stick.json
./run.sh check stick2layout/examples/NAND2.stick.json
./run.sh build stick2layout/examples/NAND2.stick.json --optimize --library GatesLib
```

## Limitations

- Flat CDL/SPICE, up to 12 four-terminal MOS devices. Numeric W and L, m=1 and nf=1.
- One diffusion row per type, up to 16 gate columns. For folded devices draw multiple fingers and connect their gates.
- `OPTIMAL` applies to the routing options searched. `FEASIBLE` means the layout passed the checks but a smaller one may exist.

[How it works](docs/development.md) · [Contributing and tests](CONTRIBUTING.md)

## License

The code, docs and examples are licensed under [GNU GPL v3](LICENSE).
The bundled [OpenROAD driver](stick2layout/deck/LICENSE_BUILD_RUN_SCRIPTS) retains its BSD 3-Clause license. See [third-party notices](stick2layout/deck/NOTICE.txt).
