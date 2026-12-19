#!/bin/sh
# usage: make_gifs.sh VIDEO MARKS.json OUTDIR   (MARKS.json is written by compose_demo.py --marks)
V=$1; OUT=$3; mkdir -p "$OUT"; RANGES=$(mktemp); trap 'rm -f "$RANGES"' EXIT
python3 - "$2" > "$RANGES" <<'P'
import json,sys
m=json.load(open(sys.argv[1])); order=["hook","fix","webapp-qa","freecad-box-stl","blender-render","three-errands","proof","end","total"]
for a,b in zip(order,order[1:]):
    if a in("webapp-qa","freecad-box-stl","blender-render","three-errands"): print(a,m[a],round(m[b]-m[a],2))
P
while read n s d; do
 ffmpeg -nostdin -v error -y -ss $s -t $d -i "$V" -vf "fps=12,scale=800:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle" -loop 0 "$OUT/$n.gif"
done < "$RANGES"
