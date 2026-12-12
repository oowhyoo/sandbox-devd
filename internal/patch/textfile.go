package patch

import "strings"

const utf8BOM = "\xEF\xBB\xBF"

type lineEnding int

const (
	endingNone lineEnding = iota
	endingLF
	endingCRLF
	endingCR
)

func (e lineEnding) str() string {
	switch e {
	case endingLF:
		return "\n"
	case endingCRLF:
		return "\r\n"
	case endingCR:
		return "\r"
	default:
		return ""
	}
}

type sourceLine struct {
	text   string
	ending lineEnding
}

type replacement struct {
	startIdx int
	oldLen   int
	newLines []string
}

type sourceFile struct {
	hasBOM          bool
	lines           []sourceLine
	preferredEnding lineEnding
}

func parseSourceFile(contents string) *sourceFile {
	sf := &sourceFile{preferredEnding: endingNone}
	if strings.HasPrefix(contents, utf8BOM) {
		sf.hasBOM = true
		contents = strings.TrimPrefix(contents, utf8BOM)
	}

	lineStart := 0
	for cursor := 0; cursor < len(contents); {
		var end lineEnding
		var endLen int
		switch contents[cursor] {
		case '\r':
			if cursor+1 < len(contents) && contents[cursor+1] == '\n' {
				end, endLen = endingCRLF, 2
			} else {
				end, endLen = endingCR, 1
			}
		case '\n':
			end, endLen = endingLF, 1
		default:
			cursor++
			continue
		}
		if sf.preferredEnding == endingNone {
			sf.preferredEnding = end
		}
		sf.lines = append(sf.lines, sourceLine{
			text:   contents[lineStart:cursor],
			ending: end,
		})
		cursor += endLen
		lineStart = cursor
	}

	if lineStart < len(contents) {
		sf.lines = append(sf.lines, sourceLine{
			text:   contents[lineStart:],
			ending: endingNone,
		})
	}
	if sf.preferredEnding == endingNone {
		sf.preferredEnding = endingLF
	}
	return sf
}

func (sf *sourceFile) lineTexts() []string {
	out := make([]string, len(sf.lines))
	for i, l := range sf.lines {
		out[i] = l.text
	}
	return out
}

func (sf *sourceFile) applyReplacements(reps []replacement) {
	newLines := make([]sourceLine, 0, len(sf.lines))
	srcIdx := 0
	for _, rep := range reps {
		if rep.startIdx > srcIdx {
			newLines = append(newLines, sf.lines[srcIdx:rep.startIdx]...)
		}
		for _, text := range rep.newLines {
			newLines = append(newLines, sourceLine{
				text:   text,
				ending: sf.preferredEnding,
			})
		}
		srcIdx = rep.startIdx + rep.oldLen
	}
	if srcIdx < len(sf.lines) {
		newLines = append(newLines, sf.lines[srcIdx:]...)
	}
	for i := range newLines {
		if newLines[i].ending == endingNone {
			newLines[i].ending = sf.preferredEnding
		}
	}
	sf.lines = newLines
}

func (sf *sourceFile) intoContents() string {
	var b strings.Builder
	if sf.hasBOM {
		b.WriteString(utf8BOM)
	}
	for _, l := range sf.lines {
		b.WriteString(l.text)
		b.WriteString(l.ending.str())
	}
	return b.String()
}
