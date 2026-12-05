#!/usr/bin/env bash
# Build the native tracker on the Pi (needs libopencv-{core,imgproc,video}-dev).
set -euo pipefail
cd "$(dirname "$0")"
g++ -O3 -mcpu=cortex-a53 -std=c++17 -shared -fPIC -Wall tracker.cpp -o libmischief_track.so \
  -I/usr/include/opencv4 -lopencv_core -lopencv_imgproc -lopencv_video
