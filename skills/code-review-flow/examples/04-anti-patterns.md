# Example 4: Anti-Patterns to Avoid

## ❌ Anti-Pattern 1: Compound Commands

**DON'T:**
```bash
# This triggers permission prompts!
BASE_SHA=$(python3 <skill base dir>/../shepherd-pr-repair/review_scope.py --merge-base) && HEAD_SHA=$(git rev-parse HEAD) && echo "$BASE_SHA..$HEAD_SHA"
```

**WHY:** Compound commands with variable assignments require shell execution permissions.

**DO INSTEAD:**
```bash
# Run as separate commands
python3 <skill base dir>/../shepherd-pr-repair/review_scope.py --merge-base
```
Then in a separate call:
```bash
git rev-parse HEAD
```

---

## ❌ Anti-Pattern 2: Unnecessary Bash Calls

**DON'T:**
```
User: "Review my last commit"

Assistant runs:
git rev-parse HEAD~1
git rev-parse HEAD
```

**WHY:** The request names the range (the last commit), so `HEAD~1` can be used directly!

**DO INSTEAD:**
```
Task(general-purpose, "Review last commit"):
  Base: HEAD~1
  Head: HEAD
```

Git accepts symbolic references - no need to resolve them to SHAs.

---

## ❌ Anti-Pattern 3: Missing Context

**DON'T:**
```
Task(general-purpose):
  Base: abc123
  Head: def456
```

**WHY:** Code reviewer has no idea what was implemented or why!

**DO INSTEAD:**
```
Task(general-purpose, "Review login feature"):

  ## What Was Implemented
  Added JWT-based authentication with refresh tokens

  ## Requirements
  Issue #543 - Secure login with session management

  Base: abc123
  Head: def456
```

Always provide context about what was built and why.

---

## ❌ Anti-Pattern 4: Too Broad Review Range

**DON'T:**
```
User: "Review my work this week"
Assistant reviews 127 commits from Monday to Friday
```

**WHY:** Too many changes to review meaningfully. Code reviewer will be overwhelmed.

**DO INSTEAD:**
Break into smaller reviews:
- Review per feature/fix
- Review per day
- Review per PR

```
User: "Review today's login feature work"
Assistant: Reviews 3 focused commits
```

---

## ❌ Anti-Pattern 5: Ignoring gitStatus

**DON'T:**
```
Assistant: Let me run git status to see what's changed
```

**WHY:** gitStatus is already in the system prompt! It's provided at conversation start.

**DO INSTEAD:**
```
Assistant: I can see from gitStatus:
  Current branch: fix-1234
  Recent commits show: d0e856b
```

Check the system prompt first before running redundant commands.

---

## ✅ Best Practices Summary

1. **Use symbolic references** (`HEAD`, `HEAD~1`) when the request names the range, instead of resolving to SHAs
2. **Check context first** - gitStatus, recent command output, conversation history
3. **Provide clear context** - explain what was built and why
4. **Keep reviews focused** - one feature/fix at a time
5. **Avoid compound commands** - run git commands separately
6. **Read before running** - check gitStatus before `git status`, etc.

---

## Quick Reference: Getting SHAs

**Priority Order:**
1. **Context** - gitStatus, recent git output, conversation history
2. **A range the request names** - `HEAD`, `HEAD~1`, etc., used directly
3. **Merge-base** - neither gives a range; run `review_scope.py --merge-base` then `git rev-parse HEAD` as separate calls, and stop if the script exits non-zero

**Never:**
- Compound commands with `&&`
- Variable assignments `SHA=$(...)`
- Unnecessary command substitution
