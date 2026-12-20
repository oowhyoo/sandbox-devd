package patch

import "sync"

type pathLockEntry struct {
	mu   sync.Mutex
	refs int
}

// PerPathLocker serializes operations targeting the same canonical file path
// while allowing distinct paths to execute concurrently without blocking.
type PerPathLocker struct {
	mu      sync.Mutex
	entries map[string]*pathLockEntry
}

// NewPerPathLocker creates an empty PerPathLocker.
func NewPerPathLocker() *PerPathLocker {
	return &PerPathLocker{entries: make(map[string]*pathLockEntry)}
}

// Lock acquires an exclusive lock for canonPath and returns an unlock function
// that releases the lock and prunes unused entries.
func (l *PerPathLocker) Lock(canonPath string) func() {
	l.mu.Lock()
	entry, ok := l.entries[canonPath]
	if !ok {
		entry = &pathLockEntry{}
		l.entries[canonPath] = entry
	}
	entry.refs++
	l.mu.Unlock()

	entry.mu.Lock()
	return func() {
		entry.mu.Unlock()
		l.mu.Lock()
		entry.refs--
		if entry.refs == 0 {
			delete(l.entries, canonPath)
		}
		l.mu.Unlock()
	}
}
