package main

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"sort"
	"strings"

	"github.com/nanolathe-gg/nanolathe/internal/aikit"
	"github.com/nanolathe-gg/nanolathe/internal/pool"
)

// llmBrain exchanges one observation and one command batch per think through
// standard streams. The arena process waits, so game time does not advance
// while the model reasons. This is a local research controller, not an engine
// AI or a network multiplayer implementation.
type llmBrain struct{ reader *bufio.Reader }

func init() {
	registerBrain("llm", func(map[string]string) aikit.Brain { return &llmBrain{reader: bufio.NewReader(os.Stdin)} })
}
func (*llmBrain) Name() string    { return "llm" }
func (*llmBrain) Init(*aikit.Kit) {}

type gameUnit struct {
	ID          uint32    `json:"id"`
	Gen         uint32    `json:"generation"`
	Type        string    `json:"type"`
	X           int32     `json:"x"`
	Z           int32     `json:"z"`
	HP          int32     `json:"hp"`
	MaxHP       int32     `json:"max_hp"`
	Built       bool      `json:"built"`
	Order       int       `json:"order"`
	Queue       int32     `json:"queue"`
	Role        uint32    `json:"role"`
	AirDPS      int32     `json:"air_dps"`
	SurfaceDPS  int32     `json:"surface_dps"`
	WeaponRange int32     `json:"weapon_range"`
	Speed       int32     `json:"speed"`
	Name        string    `json:"name,omitempty"`
	Description string    `json:"description,omitempty"`
	Options     []product `json:"build_options,omitempty"`
}
type product struct {
	Key         string `json:"key"`
	Metal       int32  `json:"metal"`
	Energy      int32  `json:"energy"`
	Role        uint32 `json:"role"`
	AirDPS      int32  `json:"air_dps"`
	SurfaceDPS  int32  `json:"surface_dps"`
	WeaponRange int32  `json:"weapon_range"`
	Speed       int32  `json:"speed"`
	Name        string `json:"name,omitempty"`
	Description string `json:"description,omitempty"`
}
type spot struct {
	Index int   `json:"index"`
	X     int32 `json:"x"`
	Z     int32 `json:"z"`
	Metal int32 `json:"metal"`
}
type action struct {
	Kind    string `json:"kind"`
	Actor   uint32 `json:"actor"`
	Product string `json:"product"`
	X       int32  `json:"x"`
	Z       int32  `json:"z"`
	Spot    int32  `json:"spot"`
	Count   int32  `json:"count"`
	Target  uint32 `json:"target"`
}
type response struct {
	Commands []action `json:"commands"`
}

func (b *llmBrain) Think(k *aikit.Kit, o *aikit.Obs) {
	own := make([]gameUnit, 0, len(o.Own))
	for _, u := range o.Own {
		if u.Info == nil {
			continue
		}
		q := gameUnit{ID: uint32(u.H), Gen: u.Gen, Type: u.Info.Key, X: u.X, Z: u.Z, HP: u.HP, MaxHP: u.MaxHP, Built: u.Built, Order: int(u.Order), Queue: u.QueueLen, Role: uint32(u.Info.Role), AirDPS: u.Info.AirDPS, SurfaceDPS: u.Info.SurfaceDPS(), WeaponRange: u.Info.Range, Speed: u.Info.Speed}
		if u.Info.Def != nil {
			q.Name, q.Description = u.Info.Def.Name, u.Info.Def.Description
		}
		for _, p := range u.Info.Builds {
			if p != nil {
				item := product{Key: p.Key, Metal: p.Metal, Energy: p.Energy, Role: uint32(p.Role), AirDPS: p.AirDPS, SurfaceDPS: p.SurfaceDPS(), WeaponRange: p.Range, Speed: p.Speed}
				if p.Def != nil {
					item.Name, item.Description = p.Def.Name, p.Def.Description
				}
				q.Options = append(q.Options, item)
			}
		}
		own = append(own, q)
	}
	enemy := make([]map[string]any, 0, len(o.Enemy))
	for _, e := range o.Enemy {
		typ := "unknown"
		if e.Visible && e.Info != nil {
			typ = e.Info.Key
		}
		contact := map[string]any{"id": uint32(e.H), "type": typ, "x": e.X, "z": e.Z, "visible": e.Visible}
		if e.Visible && e.Info != nil {
			contact["role"] = uint32(e.Info.Role)
			if e.Info.Def != nil {
				contact["name"], contact["description"] = e.Info.Def.Name, e.Info.Def.Description
			}
		}
		enemy = append(enemy, contact)
	}
	spots := make([]spot, 0, len(k.Map.Spots))
	for i, s := range k.Map.Spots {
		spots = append(spots, spot{i, s.X, s.Z, s.Metal})
	}
	sort.SliceStable(spots, func(i, j int) bool {
		a, c := spots[i], spots[j]
		dx, dz := int64(a.X-k.Map.HomeX), int64(a.Z-k.Map.HomeZ)
		ex, ez := int64(c.X-k.Map.HomeX), int64(c.Z-k.Map.HomeZ)
		return dx*dx+dz*dz < ex*ex+ez*ez
	})
	if len(spots) > 20 {
		spots = spots[:20]
	}
	obs := map[string]any{"tick": o.Tick, "metal": o.Metal, "energy": o.Energy, "home": []int32{k.Map.HomeX, k.Map.HomeZ}, "map_width": k.Map.WorldW, "map_height": k.Map.WorldH, "start_positions": k.Map.Starts, "units": own, "enemies": enemy, "metal_spots": spots, "last_result": k.Last, "order_codes": map[string]int{"idle": int(aikit.OrderIdle), "build": int(aikit.OrderBuild), "get_built": int(aikit.OrderGetBuilt)}}
	data, err := json.Marshal(obs)
	if err != nil {
		fmt.Fprintln(os.Stderr, "llm observation:", err)
		return
	}
	fmt.Printf("TA_OBS %s\n", data)
	line, err := b.reader.ReadString('\n')
	if err != nil {
		fmt.Fprintln(os.Stderr, "llm response:", err)
		return
	}
	if !strings.HasPrefix(line, "TA_ACT ") {
		fmt.Fprintln(os.Stderr, "llm response: missing TA_ACT prefix")
		return
	}
	var r response
	if err = json.Unmarshal([]byte(strings.TrimPrefix(line, "TA_ACT ")), &r); err != nil {
		fmt.Fprintln(os.Stderr, "llm response:", err)
		return
	}
	if len(r.Commands) > 8 {
		r.Commands = r.Commands[:8]
	}
	used := make(map[uint32]bool)
	for _, a := range r.Commands {
		if used[a.Actor] {
			continue
		}
		used[a.Actor] = true
		var u *aikit.OwnUnit
		for i := range o.Own {
			if uint32(o.Own[i].H) == a.Actor {
				u = &o.Own[i]
				break
			}
		}
		if u == nil || u.Info == nil || !u.Built {
			continue
		}
		switch a.Kind {
		case "build", "produce":
			var p *aikit.UnitInfo
			for _, v := range u.Info.Builds {
				if v != nil && strings.EqualFold(v.Key, a.Product) {
					p = v
					break
				}
			}
			if p == nil {
				continue
			}
			if a.Kind == "build" {
				if a.Spot < -1 || int(a.Spot) >= len(k.Map.Spots) {
					continue
				}
				if a.X < 0 || a.Z < 0 || a.X >= k.Map.WorldW || a.Z >= k.Map.WorldH {
					continue
				}
				k.Build(u.H, p, a.X, a.Z, a.Spot, 0, false)
			} else {
				if a.Count < 1 || a.Count > 10 {
					continue
				}
				k.Produce(u.H, p, a.Count)
			}
		case "move":
			if a.X >= 0 && a.Z >= 0 && a.X < k.Map.WorldW && a.Z < k.Map.WorldH {
				k.Move([]pool.Handle{u.H}, a.X, a.Z, false)
			}
		case "attack":
			for _, e := range o.Enemy {
				if e.Visible && uint32(e.H) == a.Target && a.Target != 0 {
					k.Attack([]pool.Handle{u.H}, e.H, false)
					break
				}
			}
		}
	}
}
