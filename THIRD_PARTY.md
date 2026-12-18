# Third-party notices

## FirmAE and firmadyne libnvram

`lib/re-emu-nvram.py` includes FirmAE's list of NVRAM default-file paths and
its generic NVRAM values (from `sources/libnvram/config.h`), and follows its
`scripts/inferDefault.py` idea of finding default files by the keys the
firmware asks for. `lib/re-emu-preload.c` follows the list of vendor NVRAM
function names in FirmAE's `sources/libnvram/alias.c`. The code here is
written afresh; those lists and ideas come from:

- FirmAE, https://github.com/pr0v3rbs/FirmAE
- firmadyne libnvram, which FirmAE builds on

Both under the MIT License:

```
The MIT License (MIT)

Copyright (c) 2015 - 2016, Daming Dominic Chen
Copyright (c) 2017 - 2020, Mingeun Kim, Dongkwan Kim, Eunsoo Kim

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
