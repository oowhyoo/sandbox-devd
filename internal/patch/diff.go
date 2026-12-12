package patch

import (
	"fmt"
	"strings"
)

type diffGroup struct {
	reps []replacement
}

// formatUnifiedDiff renders a compact unified diff with contextRadius lines
// around each replacement span, matching Codex's unified_diff_from_chunks format.
func formatUnifiedDiff(origLines []string, reps []replacement, contextRadius int) string {
	if len(reps) == 0 {
		return ""
	}
	if contextRadius < 0 {
		contextRadius = 1
	}
	groups := groupReplacements(reps, contextRadius)
	var out strings.Builder
	delta := 0
	for _, g := range groups {
		delta = renderDiffGroup(&out, origLines, g, contextRadius, delta)
	}
	return out.String()
}

func groupReplacements(reps []replacement, contextRadius int) []diffGroup {
	var groups []diffGroup
	for _, r := range reps {
		if len(groups) == 0 {
			groups = append(groups, diffGroup{reps: []replacement{r}})
			continue
		}
		prev := groups[len(groups)-1].reps
		last := prev[len(prev)-1]
		if r.startIdx-(last.startIdx+last.oldLen) <= 2*contextRadius {
			groups[len(groups)-1].reps = append(prev, r)
			continue
		}
		groups = append(groups, diffGroup{reps: []replacement{r}})
	}
	return groups
}

func renderDiffGroup(out *strings.Builder, origLines []string, g diffGroup, contextRadius, delta int) int {
	first := g.reps[0]
	last := g.reps[len(g.reps)-1]
	oldStart := maxInt(0, first.startIdx-contextRadius)
	oldEnd := minInt(len(origLines), last.startIdx+last.oldLen+contextRadius)
	newStart := oldStart + delta

	var body strings.Builder
	oldCount, newCount := 0, 0
	cur := oldStart
	for _, r := range g.reps {
		n := writeContextLines(&body, origLines[cur:r.startIdx])
		oldCount += n
		newCount += n
		oldCount += writePrefixedLines(&body, '-', origLines[r.startIdx:r.startIdx+r.oldLen])
		newCount += writePrefixedLines(&body, '+', r.newLines)
		cur = r.startIdx + r.oldLen
		delta += len(r.newLines) - r.oldLen
	}
	n := writeContextLines(&body, origLines[cur:oldEnd])
	oldCount += n
	newCount += n

	fmt.Fprintf(out, "@@ -%s +%s @@\n",
		formatRange(oldStart+1, oldCount),
		formatRange(newStart+1, newCount),
	)
	out.WriteString(body.String())
	return delta
}

func writeContextLines(b *strings.Builder, lines []string) int {
	return writePrefixedLines(b, ' ', lines)
}

func writePrefixedLines(b *strings.Builder, prefix byte, lines []string) int {
	for _, line := range lines {
		b.WriteByte(prefix)
		b.WriteString(line)
		b.WriteByte('\n')
	}
	return len(lines)
}

func formatRange(start, count int) string {
	if count == 1 {
		return fmt.Sprintf("%d", start)
	}
	return fmt.Sprintf("%d,%d", start, count)
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
