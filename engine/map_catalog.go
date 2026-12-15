// ta-map-catalog lists playable map pairs and exports their authored minimaps.
package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"image"
	"image/color"
	"image/png"
	"os"
	"path/filepath"
	"sort"
	"strings"

	"github.com/nanolathe-gg/nanolathe/formats"
	"github.com/nanolathe-gg/nanolathe/internal/palette"
	"github.com/nanolathe-gg/nanolathe/vfs"
)

type entry struct {
	Name    string `json:"name"`
	Players string `json:"players,omitempty"`
	Size    string `json:"size,omitempty"`
}

func run() error {
	root := flag.String("root", "", "game content root")
	requested := flag.String("map", "", "export named map minimap as PNG to stdout")
	flag.Parse()
	if *root == "" {
		return fmt.Errorf("-root is required")
	}
	fs := vfs.New()
	defer fs.Close()
	if err := fs.MountGameDirectory(*root); err != nil {
		return fmt.Errorf("mount game directory: %w", err)
	}
	paths := map[string]string{}
	for _, e := range fs.Entries() {
		path := filepath.ToSlash(e.Path)
		low := strings.ToLower(path)
		if !e.IsDir && strings.HasPrefix(low, "maps/") && (strings.HasSuffix(low, ".tnt") || strings.HasSuffix(low, ".ota")) {
			paths[low] = path
		}
	}
	maps := []entry{}
	terrains := map[string]string{}
	for lower, path := range paths {
		if !strings.HasSuffix(lower, ".tnt") {
			continue
		}
		base := strings.TrimSuffix(strings.TrimPrefix(lower, "maps/"), ".tnt")
		if strings.Contains(base, "/") {
			continue
		}
		otaPath, ok := paths["maps/"+base+".ota"]
		if !ok {
			continue
		}
		ota, err := formats.LoadOTAFile(fs, otaPath)
		if err != nil || !ota.HasNetworkSchema() {
			continue
		}
		name := strings.TrimSuffix(filepath.Base(path), filepath.Ext(path))
		maps = append(maps, entry{Name: name, Players: ota.NumPlayers, Size: ota.Size})
		terrains[strings.ToLower(name)] = path
	}
	sort.Slice(maps, func(i, j int) bool { return strings.ToLower(maps[i].Name) < strings.ToLower(maps[j].Name) })
	if *requested == "" {
		return json.NewEncoder(os.Stdout).Encode(maps)
	}
	path, ok := terrains[strings.ToLower(*requested)]
	if !ok {
		return fmt.Errorf("map not found in playable catalogue")
	}
	t, err := formats.LoadTNTFile(fs, path)
	if err != nil {
		return err
	}
	w, h := int64(t.MinimapWidth), int64(t.MinimapHeight)
	ew, eh := int64(t.Width)*16-32, int64(t.Height)*16-128
	if !t.MiniMapPresent || w <= 0 || h <= 0 || w > 1024 || h > 1024 || w*h > int64(len(t.Minimap)) || ew <= 0 || eh <= 0 {
		return fmt.Errorf("authored minimap unavailable")
	}
	cw, ch := w, h
	if ew < eh {
		cw = ew * w / eh
	} else {
		ch = eh * h / ew
	}
	if cw <= 0 || ch <= 0 {
		return fmt.Errorf("invalid minimap dimensions")
	}
	tables, err := palette.Load(fs)
	if err != nil {
		return err
	}
	colors := make(color.Palette, 256)
	for i, rgb := range tables.Base {
		colors[i] = color.RGBA{R: rgb[0], G: rgb[1], B: rgb[2], A: 255}
	}
	picture := image.NewPaletted(image.Rect(0, 0, int(cw), int(ch)), colors)
	for y := int64(0); y < ch; y++ {
		copy(picture.Pix[y*cw:(y+1)*cw], t.Minimap[y*w:y*w+cw])
	}
	return png.Encode(os.Stdout, picture)
}
func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
