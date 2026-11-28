# THUNDERSTRUCK

> **Standalone:** runs on a single Raspberry Pi with an internet connection. Set the radar center for your area in `settings.ini`. The built-in city labels cover North Texas only.

A 1970s/80s TV-weather radar for a CRT. Live NOAA reflectivity over North Texas is painted by a rotating orange sweep onto a slow-decay amber phosphor, under a "plastic overlay" of orange state lines and white airport codes for the cities, over a JOAN JET-style blue map of freeways and rivers, with JOAN JET's vignette. It shows current conditions only, with no time lapse.

Part of the METAL SHOP Raspberry Pi CRT fleet (see [mcbrain](https://github.com/LawtonBarnes/mcbrain)). It runs under STRINGS like the other apps and writes straight to `/dev/fb0`.

## The look

- Black screen with a pure-blue (#0000FF) map of freeways (glowing), ~2 px rivers (Red River included) and ~1 px county lines, styled after JOAN JET.
- #FFA500 orange state lines, and white city labels as 3-letter airport codes, OKC to AUS (VCR OSD Mono at JOAN JET's callsign size, antialiased).
- JOAN JET's vignette (`vignette.png`) over everything except the city labels, dithered so it has no bands.
- Sweep #FFA500, one revolution every 12 seconds, with a short fading fan behind it.
- Rain lights up as the sweep passes. It holds full brightness for 90 degrees, then fades out over the next 90.
- Rain is deliberately coarse: soft amber blobs that run deep red-orange where it's light and yellow-white in heavy cores.
- New radar data only appears where the sweep passes over it, the way the real thing repainted once per turn.
- Laid out at 1024x768 (4:3). On a 720x480 NTSC framebuffer the CRT stretches it back to shape.

## Data

NOAA/NCEP's GeoServer WMS layer `conus_bref_qcd` (the MRMS quality-controlled base reflectivity mosaic, updated about every 2 minutes) is fetched as a PNG for the map's lat/lon box every `refresh_minutes`. Its colors are mapped back to dBZ, averaged down to a 160x120 grid, and blurred up into blobs. If a fetch fails, the last picture stays up and the fetch retries a minute later.

## Rendering

Each frame is one table lookup: `LUT[base + age]`.

- **Angle map:** each pixel's bearing from the radar, 1024 steps per turn, computed once in true 4:3 geometry.
- **Base:** each pixel's overlay level and echo level, packed into one index.
- **LUT:** the final framebuffer pixel for every combination of overlay level, echo level and age (how far behind the sweep the pixel is). The phosphor decay and the sweep fan both live in this table.

On a Pi 3B+ at 720x480 this runs at 30 fps on about 70% of one core.

## Remote

- BACK: ABOUT screen (source, last update, center, range, sweep, refresh)
- Home / Q / Esc: quit
- Power: shutdown dialog

## Install

```sh
sudo git clone https://github.com/LawtonBarnes/thunderstruck /opt/thunderstruck
sudo chown -R metalshop:metalshop /opt/thunderstruck
sudo install -m 755 /opt/thunderstruck/thunderstruck-launcher /usr/local/bin/thunderstruck
```

Needs `python3-pygame`, `python3-numpy` and `python3-evdev`. `settings.ini` is optional; see `settings.example.ini`.

`python3 thunderstruck.py --snapshot out.png [--size 1024x768] [--at DEGREES]` renders one frame with live data without touching the framebuffer.

## Map

`data/map.json` (state lines, counties, freeways and rivers) is built from [Natural Earth](https://www.naturalearthdata.com/) 10m data (public domain) by `tools/build_map.py`. City positions and their airport codes are in `CITIES` in `thunderstruck.py`.

## Credits

- Radar: NOAA / NWS / NCEP MRMS.
- Font: VCR OSD Mono by Riciery Leal.
