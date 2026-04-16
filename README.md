# my-skills

Personal OpenCode skills collection.

## Structure

```
my-skills/
├── skills/
│   ├── .template/        # Copy this to create a new skill
│   │   ├── SKILL.md
│   │   ├── references/
│   │   ├── scripts/
│   │   └── assets/
│   └── <skill-name>/     # One directory per skill
│       ├── SKILL.md      # required
│       ├── references/   # detailed docs (optional)
│       ├── scripts/      # reusable utilities (optional)
│       └── assets/       # templates, images (optional)
```

## Adding a New Skill

```bash
cp -r skills/.template skills/my-new-skill
# Edit skills/my-new-skill/SKILL.md
```

## Installing / Linking

Symlink skills into OpenCode config:

```bash
for skill in skills/*/; do
  skill_name=$(basename "$skill")
  ln -sf "$(pwd)/$skill" ~/.config/opencode/skills/"$skill_name"
done
```

Or link the whole directory:

```bash
ln -sf $(pwd)/skills/* ~/.config/opencode/skills/
```
