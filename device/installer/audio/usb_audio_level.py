#!/usr/bin/env python3
"""Set USB playback mixers to unity gain; never modify HDMI or player volume."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


def apply_levels(card: str | None = None, proc_root: Path = Path('/proc/asound')) -> int:
    if card is not None and not card.isdigit():
        raise ValueError('card index must be numeric')
    cards = [proc_root / f'card{card}'] if card is not None else sorted(proc_root.glob('card[0-9]*'))
    failures = 0
    for directory in cards:
        # usbid is exposed by snd-usb-audio, but not by onboard HDMI cards.
        if not (directory / 'usbid').is_file():
            continue
        index = directory.name.removeprefix('card')
        if not index.isdigit():
            continue
        try:
            result = subprocess.run(['amixer', '-c', index, 'scontrols'],
                                    capture_output=True, text=True, check=True, timeout=10)
            controls = re.findall(r"Simple mixer control '([^']+)',0", result.stdout)
            playback = [name for name in ('Speaker', 'PCM', 'Headphone', 'Master') if name in controls]
            if not playback:
                print(f'USB card {index}: no supported playback mixer; unchanged')
                continue
            for name in playback:
                subprocess.run(['amixer', '-c', index, 'sset', name, '100%', 'unmute'],
                               check=True, timeout=10)
            subprocess.run(['alsactl', 'store', index], check=True, timeout=10)
            print(f'USB card {index}: playback hardware level 100%, state saved')
        except (OSError, subprocess.SubprocessError) as exc:
            failures += 1
            print(f'USB card {index}: {type(exc).__name__}', file=sys.stderr)
    return 1 if failures else 0


if __name__ == '__main__':
    raise SystemExit(apply_levels(sys.argv[1] if len(sys.argv) > 1 else None))
