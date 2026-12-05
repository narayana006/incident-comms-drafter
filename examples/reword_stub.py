"""Stand-in for a model, for trying --reword-cmd without one: swaps a few phrases."""
import sys

prompt = sys.stdin.read()
text = prompt.split("\n---\n", 1)[1].rsplit("\n---", 1)[0]
print(text.replace("We have identified the cause of the issue affecting",
                   "We know what is behind the problem affecting"))
