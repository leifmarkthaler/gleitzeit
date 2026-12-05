# Validation Behavior Guide

## Overview

Validation tasks control downstream task execution through the `on_failure` parameter. There are four behaviors when validation returns `valid: false`:

1. **`skip`** - Task doesn't run (wasn't needed)
2. **`fail`** - Task can't run (critical failure)
3. **`block`** - Task is blocked (prevented for good)
4. **`continue`** - Task runs anyway

A skipped or blocked task resolves every task downstream of it the same way (they can never get their inputs).

## Behavior Definitions

### Skip (Default)
- **Status**: `SKIPPED`
- **Meaning**: Task was optional and conditions weren't met
- **Workflow Impact**: Continues normally, task (and its downstream tasks) is just skipped; the workflow ends as `completed_with_skips`
- **Use When**: Task is conditional/optional

### Fail
- **Status**: `FAILED`
- **Meaning**: Task was required but can't proceed
- **Workflow Impact**: The workflow fails at once (hard-fail policy); the task is not retried automatically
- **Use When**: Critical validations, mandatory requirements

### Block
- **Status**: `BLOCKED`
- **Meaning**: Task is prevented from running (unrecoverable - it does not wait)
- **Workflow Impact**: Other branches keep running; the workflow ends as FAILED (like failed tasks)
- **Use When**: Gate control failed, manual intervention would be needed

## Configuration

Set `on_failure` in the validation task:

```yaml
# Skip behavior (default)
- name: validate_optional
  protocol: validation/v1
  method: validation/evaluate
  params:
    conditions:
      - expression: "user_type == 'premium'"
    on_failure: "skip"  # Optional features skipped for basic users

# Fail behavior
- name: validate_critical
  protocol: validation/v1
  method: validation/evaluate
  params:
    conditions:
      - expression: "auth_token is not None"
    on_failure: "fail"  # Security requirement - must pass

# Block behavior
- name: validate_gate
  protocol: validation/v1
  method: validation/evaluate
  params:
    conditions:
      - expression: "approval_received == True"
    on_failure: "block"  # No approval: blocked for good, workflow fails
```

## Examples

### Example 1: Skip Optional Processing

```yaml
tasks:
  - name: user
    protocol: python/v1
    method: python/execute
    params:
      code: result = {"subscription": "basic"}

  - name: check_premium_features
    protocol: validation/v1
    method: validation/evaluate
    dependencies: [user]     # it uses ${user.subscription}
    params:
      conditions:
        - expression: "subscription == 'premium'"
      on_failure: "skip"
      context:
        subscription: "${user.subscription}"

  - name: advanced_analytics
    dependencies: [check_premium_features]
    # SKIPPED for basic users, runs for premium users
    protocol: python/v1
    method: python/execute
```

### Example 2: Fail on Security Violation

```yaml
tasks:
  - name: security_check
    protocol: validation/v1
    method: validation/evaluate
    params:
      conditions:
        - expression: "api_key is not None"
        - expression: "api_key_valid == True"
      mode: "all"
      on_failure: "fail"

  - name: access_api
    dependencies: [security_check]
    # FAILED if security check fails - workflow stops
    protocol: http/v1
    method: http/post
    params:
      url: https://api.example.com/access
```

### Example 3: Block Without Approval

Expressions use Python syntax: `True`/`False`/`None` (a lowercase `true` is an unknown name, so the condition evaluates to false).

```yaml
tasks:
  - name: approval_gate
    protocol: validation/v1
    method: validation/evaluate
    params:
      conditions:
        - expression: "manager_approved == True"
      on_failure: "block"

  - name: execute_transaction
    dependencies: [approval_gate]
    # BLOCKED if not approved (it does not wait - to wait for an approval,
    # use a signal/v1 wait task before the validation)
    protocol: python/v1
    method: python/execute
```

## Workflow Status Impact

Different behaviors affect overall workflow status differently:

```
Scenario 1: Tasks with "skip"
├── validate_optional (valid=false)
└── optional_task (SKIPPED)
Workflow Status: COMPLETED_WITH_SKIPS

Scenario 2: Tasks with "fail"
├── validate_critical (valid=false)
└── critical_task (FAILED)
Workflow Status: FAILED

Scenario 3: Tasks with "block"
├── validate_gate (valid=false)
└── gated_task (BLOCKED)
Workflow Status: FAILED (has blocked tasks)
```

## Decision Guide

### Use SKIP when:
- ✅ Feature flags / A/B testing
- ✅ Optional enhancements
- ✅ Conditional branches
- ✅ Graceful degradation

### Use FAIL when:
- ❌ Security requirements
- ❌ Data integrity checks
- ❌ Critical preconditions
- ❌ Compliance validation

### Use BLOCK when:
- 🚫 Gate check failed permanently
- 🚫 Access denied (no retry possible)
- 🚫 Quota exceeded (won't reset in workflow)
- 🚫 Feature not available

## Best Practices

1. **Default to skip** for most conditional logic
2. **Use fail sparingly** - only for critical failures
3. **Use block** for permanent gates where the rest of the workflow may still run
4. **Document your choice** in task description
5. **Test all paths** - valid and invalid cases

## Key Differences

| Behavior | Status | Recoverable | Workflow Result | Use Case |
|----------|--------|-------------|-----------------|----------|
| **skip** | SKIPPED | N/A | completed_with_skips | Optional tasks |
| **fail** | FAILED | Via resume (`POST /workflows/{id}/retry`) | Fails | Critical requirements |
| **block** | BLOCKED | No (a resume keeps validation blocks) | Fails | Permanent gates |
| **continue** | runs | N/A | Continues normally | Informational checks |

## Implementation Notes

- The `on_failure` parameter is set on the validation task
- It applies to ALL tasks that depend on that validation
- There is no per-task override (keeps it simple)
- Default behavior is `skip` if not specified