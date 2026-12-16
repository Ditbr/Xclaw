//go:build tools

package xclawts

// Keep the binding runtime in the module graph for gomobile bind.
import _ "golang.org/x/mobile/bind"
