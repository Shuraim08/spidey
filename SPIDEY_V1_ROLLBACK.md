# SPIDEY v1.0 Rollback Guide

To inspect or revert safely without losing personal databases or settings:
```bash
cd "/home/shuraim/Desktop/BABU/projects /Ubuntu-Sky"
git log --oneline -n 10
# Example: branch from a previous checkpoint without discarding history
git checkout -b rollback-check <commit-sha>
```
Pre-Phase 4 tag: `phase4-x11-pre-architecture-247c293`. User configuration (`~/.config/ubuntu-sky/config.json`) and SQLite memory (`~/.config/ubuntu-sky/spidey_memory.db`) are outside Git tracking and remain untouched.
