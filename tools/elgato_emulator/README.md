# Standalone Elgato Wave Hardware Simulator (`tools/elgato_emulator`)

A standalone, dev-only register-level USB emulator for all **9 Elgato Wave / Stream Deck + XLR Dock** models:

- **MK.2 / Wave FX (`protocol="mk2_wavefx"`):** XLR Dock MK.2 (`0x00C7`), Wave XLR MK.2 (`0x00C9`), Wave:3 MK.2 (`0x00CA`)
- **Gen 1 UAC (`protocol="gen1"`):** Wave XLR (`0x007D`), Wave XLR Pro (`0x00B4`), XLR Dock (`0x00A1`), Wave:3 (`0x0070`), Wave:1 (`0x006E`), Wave Neo (`0x0098`)

## Quick Start

```bash
python3 tools/elgato_emulator/app.py
```

Click **Launch Sandboxed WaveController** in the simulator header bar. It starts a completely isolated WaveController instance pointed at a temporary config directory (`WAVECONTROLLER_CONFIG_DIR`) and sandbox mode (`WAVECONTROLLER_EMU_SANDBOX=1`), so your live WaveController, live PipeWire graph, and physical hardware are **never** touched.

### Headless / CLI Mode

```bash
python3 tools/elgato_emulator/app.py --headless --model wave_xlr_pro --fw 1.0.10
```

## Notes
- No proprietary Elgato firmware files are required or bundled.
- Excluded from `install.sh`, `.deb`, and `.rpm` packaging — completely dormant in production WaveController unless `WAVECONTROLLER_EMU_SOCK` is explicitly set.
- Use **Export Fixture** / **Load Fixture** to save or replay JSON register captures under `tools/elgato_emulator/fixtures/`.
