package main

import (
	"archive/tar"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
)

type syncOptions struct {
	localDir  string
	remoteDir string
	excludes  []string
	force     bool
	delOrphan bool
}

type localSyncItem struct {
	absPath string
	rel     string
	sha256  string
	size    int64
	mode    string
}

type remoteStatItem struct {
	Path   string `json:"path"`
	Exists bool   `json:"exists"`
	SHA256 string `json:"sha256"`
	Mode   string `json:"mode"`
}

func parseSyncArgs(args []string) (syncOptions, error) {
	opts := syncOptions{excludes: append([]string(nil), defaultExcludes...)}
	var pos []string
	for i := 0; i < len(args); {
		next, err := consumeSyncArg(args, i, &opts, &pos)
		if err != nil {
			return opts, err
		}
		i = next
	}
	if len(pos) != 2 {
		return opts, errors.New("usage: devctl sync <local_dir> <remote_dir> [--exclude PAT]... [--force] [--delete]")
	}
	opts.localDir = pos[0]
	opts.remoteDir = strings.TrimRight(normalizeRemotePath(pos[1]), "/")
	return opts, nil
}

func consumeSyncArg(args []string, i int, opts *syncOptions, pos *[]string) (int, error) {
	a := args[i]
	switch {
	case a == "--exclude" && i+1 < len(args):
		opts.excludes = append(opts.excludes, args[i+1])
		return i + 2, nil
	case strings.HasPrefix(a, "--exclude="):
		opts.excludes = append(opts.excludes, strings.TrimPrefix(a, "--exclude="))
		return i + 1, nil
	case a == "--force":
		opts.force = true
		return i + 1, nil
	case a == "--delete":
		opts.delOrphan = true
		return i + 1, nil
	case strings.HasPrefix(a, "-"):
		return i, fmt.Errorf("unknown option %q", a)
	default:
		*pos = append(*pos, a)
		return i + 1, nil
	}
}

func matchExclude(relSlash string, patterns []string) bool {
	for _, part := range strings.Split(relSlash, "/") {
		for _, pat := range patterns {
			if ok, _ := path.Match(pat, part); ok {
				return true
			}
		}
	}
	for _, pat := range patterns {
		if ok, _ := path.Match(pat, relSlash); ok {
			return true
		}
	}
	return false
}

func collectSyncCandidates(localDir string, excludes []string) ([]localSyncItem, error) {
	var items []localSyncItem
	err := filepath.WalkDir(localDir, func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil || p == localDir {
			return walkErr
		}
		rel, err := filepath.Rel(localDir, p)
		if err != nil {
			return err
		}
		relSlash := filepath.ToSlash(rel)
		if matchExclude(relSlash, excludes) {
			if d.IsDir() {
				return filepath.SkipDir
			}
			return nil
		}
		if d.Type()&os.ModeSymlink != 0 || d.IsDir() || !d.Type().IsRegular() {
			return nil
		}
		return appendCandidate(&items, p, relSlash, d)
	})
	sort.Slice(items, func(i, j int) bool { return items[i].rel < items[j].rel })
	return items, err
}

func appendCandidate(items *[]localSyncItem, absP, relSlash string, d fs.DirEntry) error {
	info, err := d.Info()
	if err != nil {
		return err
	}
	digest, size, err := sha256File(absP)
	if err != nil {
		return err
	}
	*items = append(*items, localSyncItem{
		absPath: absP,
		rel:     relSlash,
		sha256:  digest,
		size:    size,
		mode:    fmt.Sprintf("%04o", info.Mode().Perm()),
	})
	return nil
}

func syncManifestPath(localDir, remoteDir string) string {
	absLocal, err := filepath.Abs(localDir)
	if err != nil {
		absLocal = localDir
	}
	sum := sha256.Sum256([]byte(absLocal + "\x00" + remoteDir))
	return filepath.Join(stateDir(), "sync", hex.EncodeToString(sum[:16])+".json")
}

func loadSyncBaseline(localDir, remoteDir string) map[string]string {
	raw, err := os.ReadFile(syncManifestPath(localDir, remoteDir))
	if err != nil {
		return make(map[string]string)
	}
	var m map[string]string
	if json.Unmarshal(raw, &m) != nil || m == nil {
		return make(map[string]string)
	}
	return m
}

func saveSyncBaseline(localDir, remoteDir string, baseline map[string]string) {
	p := syncManifestPath(localDir, remoteDir)
	if os.MkdirAll(filepath.Dir(p), 0o700) != nil {
		return
	}
	raw, err := json.Marshal(baseline)
	if err == nil {
		_ = os.WriteFile(p, raw, 0o600)
	}
}

func fetchRemoteStatMap(remotePaths []string) (map[string]remoteStatItem, error) {
	out := make(map[string]remoteStatItem, len(remotePaths))
	for off := 0; off < len(remotePaths); off += 2000 {
		end := min(off+2000, len(remotePaths))
		status, raw, _, err := poolJSONRequest(http.MethodPost, "/v1/artifacts/stat", map[string]any{"paths": remotePaths[off:end]})
		if err != nil {
			return nil, err
		}
		var doc struct {
			Entries []remoteStatItem `json:"entries"`
		}
		if status != http.StatusOK || json.Unmarshal(raw, &doc) != nil {
			return nil, fmt.Errorf("stat failed HTTP %d: %s", status, string(raw))
		}
		for _, ent := range doc.Entries {
			out[ent.Path] = ent
		}
	}
	return out, nil
}

func deleteRemoteOrphans(remoteDir string, orphans []string) (int, error) {
	total := 0
	for off := 0; off < len(orphans); off += 2000 {
		end := min(off+2000, len(orphans))
		batch := make([]string, end-off)
		for i, rel := range orphans[off:end] {
			batch[i] = remoteDir + "/" + rel
		}
		status, raw, _, err := poolJSONRequest(http.MethodPost, "/v1/artifacts/delete", map[string]any{"paths": batch})
		if err != nil {
			return total, err
		}
		var doc struct {
			Deleted int `json:"deleted"`
		}
		if status != http.StatusOK || json.Unmarshal(raw, &doc) != nil {
			return total, fmt.Errorf("delete failed HTTP %d: %s", status, string(raw))
		}
		total += doc.Deleted
	}
	return total, nil
}

func isSyncConflict(c localSyncItem, st remoteStatItem, baseSHA string, force bool) bool {
	if force || baseSHA == "" || !st.Exists || st.SHA256 == "" {
		return false
	}
	return st.SHA256 != baseSHA && st.SHA256 != c.sha256
}

func isUnchangedRemote(c localSyncItem, st remoteStatItem) bool {
	return st.Exists && st.SHA256 == c.sha256 && st.Mode == c.mode
}

type syncDiffInput struct {
	candidates []localSyncItem
	remoteDir  string
	stats      map[string]remoteStatItem
	baseline   map[string]string
	force      bool
}

func diffSyncPlan(in syncDiffInput) ([]localSyncItem, []string, error) {
	localSet := make(map[string]bool, len(in.candidates))
	var changed []localSyncItem
	var conflicts []string
	for _, c := range in.candidates {
		localSet[c.rel] = true
		st := in.stats[in.remoteDir+"/"+c.rel]
		if isSyncConflict(c, st, in.baseline[c.rel], in.force) {
			conflicts = append(conflicts, c.rel)
			continue
		}
		if !isUnchangedRemote(c, st) {
			changed = append(changed, c)
		}
	}
	if len(conflicts) > 0 {
		return nil, nil, fmt.Errorf("remote modified since last sync on %s (re-pull or pass --force)", strings.Join(conflicts, ", "))
	}
	var orphans []string
	for rel := range in.baseline {
		if !localSet[rel] {
			orphans = append(orphans, rel)
		}
	}
	sort.Strings(orphans)
	return changed, orphans, nil
}

func cmdSync(args []string) int {
	opts, err := parseSyncArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
		return 2
	}
	info, err := os.Stat(opts.localDir)
	if err != nil || !info.IsDir() {
		fmt.Fprintf(os.Stderr, "devctl sync: not a directory: %s\n", opts.localDir)
		return 1
	}
	candidates, err := collectSyncCandidates(opts.localDir, opts.excludes)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
		return 1
	}
	baseline := loadSyncBaseline(opts.localDir, opts.remoteDir)
	if len(candidates) == 0 && (!opts.delOrphan || len(baseline) == 0) {
		fmt.Println("synced uploaded_files=0 uploaded_bytes=0")
		return 0
	}
	return executeSyncPlan(opts, candidates, baseline)
}

func executeSyncPlan(opts syncOptions, candidates []localSyncItem, baseline map[string]string) int {
	rpaths := make([]string, len(candidates))
	for i, c := range candidates {
		rpaths[i] = opts.remoteDir + "/" + c.rel
	}
	var stats map[string]remoteStatItem
	if len(rpaths) > 0 {
		var err error
		stats, err = fetchRemoteStatMap(rpaths)
		if err != nil {
			fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
			return 1
		}
	}
	changed, orphans, err := diffSyncPlan(syncDiffInput{
		candidates: candidates, remoteDir: opts.remoteDir, stats: stats, baseline: baseline, force: opts.force,
	})
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
		return 1
	}
	deletedCount, err := maybeDeleteOrphans(opts, orphans)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
		return 1
	}
	code := uploadSyncChanges(opts.remoteDir, changed, deletedCount)
	if code == 0 {
		persistNextBaseline(opts, candidates)
	}
	return code
}

func maybeDeleteOrphans(opts syncOptions, orphans []string) (int, error) {
	if !opts.delOrphan || len(orphans) == 0 {
		return 0, nil
	}
	return deleteRemoteOrphans(opts.remoteDir, orphans)
}

func persistNextBaseline(opts syncOptions, candidates []localSyncItem) {
	nextBase := make(map[string]string, len(candidates))
	for _, c := range candidates {
		nextBase[c.rel] = c.sha256
	}
	saveSyncBaseline(opts.localDir, opts.remoteDir, nextBase)
}

func uploadSyncChanges(remoteDir string, changed []localSyncItem, deletedCount int) int {
	delSuffix := ""
	if deletedCount > 0 {
		delSuffix = fmt.Sprintf(" deleted_files=%d", deletedCount)
	}
	if len(changed) == 0 {
		fmt.Printf("synced uploaded_files=0 uploaded_bytes=0%s\n", delSuffix)
		return 0
	}
	if len(changed) == 1 {
		return uploadSingleSyncedFile(remoteDir, changed[0], delSuffix)
	}
	return uploadChangedBatchTarGz(remoteDir, changed, delSuffix)
}

func uploadSingleSyncedFile(remoteDir string, c localSyncItem, delSuffix string) int {
	resp, body, err := putSingleFileViaPool(c.absPath, remoteDir+"/"+c.rel, c.mode, c.sha256, c.size)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl sync: upload %s: %v\n", c.rel, err)
		return 1
	}
	if resp.StatusCode != http.StatusOK {
		fmt.Fprintf(os.Stderr, "devctl sync: upload %s HTTP %d: %s\n", c.rel, resp.StatusCode, string(body))
		return 1
	}
	fmt.Printf("synced uploaded_files=1 uploaded_bytes=%d%s\n", c.size, delSuffix)
	return 0
}

func uploadChangedBatchTarGz(remoteDir string, changed []localSyncItem, delSuffix string) int {
	tmpTar, err := os.CreateTemp("", "devctl-sync-*.tar.gz")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
		return 1
	}
	tarName := tmpTar.Name()
	defer os.Remove(tarName)
	if err := packSelectedItemsTarGz(changed, tmpTar); err != nil {
		_ = tmpTar.Close()
		fmt.Fprintf(os.Stderr, "devctl sync: %v\n", err)
		return 1
	}
	_ = tmpTar.Close()
	code, wireSize, _ := uploadStagedTarGz(tarName, remoteDir, "devctl sync")
	if code == 0 {
		fmt.Printf("synced uploaded_files=%d uploaded_bytes=%d mode=batch_tar_gz%s\n", len(changed), wireSize, delSuffix)
	}
	return code
}

func packSelectedItemsTarGz(changed []localSyncItem, dst io.Writer) error {
	gzw, _ := gzip.NewWriterLevel(dst, 3)
	defer gzw.Close()
	tw := tar.NewWriter(gzw)
	defer tw.Close()
	for _, c := range changed {
		info, err := os.Stat(c.absPath)
		if err != nil {
			return err
		}
		hdr, err := tar.FileInfoHeader(info, "")
		if err != nil {
			return err
		}
		hdr.Name = c.rel
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		f, err := os.Open(c.absPath)
		if err != nil {
			return err
		}
		_, copyErr := io.Copy(tw, f)
		_ = f.Close()
		if copyErr != nil {
			return copyErr
		}
	}
	return nil
}
