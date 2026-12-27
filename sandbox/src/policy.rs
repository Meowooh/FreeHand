//! Exec-policy fallback for a managed sandbox with AskForApproval::OnRequest.
//! Command parsing, dangerous-command rules and prefix evaluation belong to Codex.
use codex_context_fragments::ContextualUserFragment;
use codex_execpolicy_rules::{Decision, Policy};
use codex_features::Feature;
use codex_prompts::{ApprovalPromptContext, PermissionsInstructions, ResolvedModelMessages};
use codex_protocol::config_types::ApprovalsReviewer;
use codex_protocol::models::PermissionProfile;
use codex_protocol::models::SandboxPermissions;
use codex_protocol::permissions::NetworkSandboxPolicy;
use codex_protocol::protocol::AskForApproval;
use codex_shell_command::bash::parse_shell_lc_plain_commands;
use codex_shell_command::is_dangerous_command::dangerous_command_match;
use serde_json::{Value, json};
use std::path::PathBuf;

#[derive(serde::Deserialize)]
pub struct Context {
    cwd: PathBuf,
    reviewer: ApprovalsReviewer,
    prefixes: Vec<Vec<String>>,
    #[serde(default)]
    network_access: bool,
}

pub fn instructions(context: Context) -> anyhow::Result<Value> {
    let mut policy = Policy::empty();
    for prefix in context.prefixes.iter().filter(|p| valid_prefix(p)) {
        policy.add_prefix_rule(prefix, Decision::Allow)?;
    }
    let profile = if context.network_access {
        PermissionProfile::workspace_write_with(&[], NetworkSandboxPolicy::Enabled, false, false)
    } else {
        PermissionProfile::workspace_write()
    };
    let (text, _) = PermissionsInstructions::with_and_without_approved_prefixes(
        &profile,
        AskForApproval::OnRequest,
        ApprovalPromptContext::new(context.reviewer, ResolvedModelMessages::bundled()),
        &policy,
        &context.cwd,
        None,
        Feature::ExecPermissionApprovals.default_enabled(),
        Feature::RequestPermissionsTool.default_enabled(),
    );
    Ok(json!(text.render().into_text()))
}

include!(concat!(env!("OUT_DIR"), "/prefixes.rs"));

fn valid_prefix(prefix: &[String]) -> bool {
    !prefix.is_empty()
        && !BANNED_PREFIX_SUGGESTIONS
            .iter()
            .any(|banned| prefix.iter().map(String::as_str).eq(banned.iter().copied()))
}

fn covers(commands: &[Vec<String>], prefixes: &[Vec<String>]) -> bool {
    let mut policy = Policy::empty();
    for prefix in prefixes.iter().filter(|p| valid_prefix(p)) {
        if policy.add_prefix_rule(prefix, Decision::Allow).is_err() {
            return false;
        }
    }
    !commands.is_empty()
        && commands
            .iter()
            .all(|cmd| policy.check(cmd, &|_| Decision::Prompt).decision == Decision::Allow)
}

pub fn inspect(
    script: &str,
    mode: SandboxPermissions,
    suggestion: Option<&Vec<String>>,
    saved: &[Vec<String>],
) -> Value {
    let argv = crate::shell_command(script);
    let dangerous = dangerous_command_match(&argv).is_some();
    let mut approved = false;
    let mut prefix_rule = None;
    if (!saved.is_empty() || mode.requires_escalated_permissions())
        && !dangerous
        && let Some(commands) = parse_shell_lc_plain_commands(&argv)
    {
        approved = covers(&commands, saved);
        if mode.requires_escalated_permissions() && !approved {
            prefix_rule =
                suggestion.filter(|prefix| covers(&commands, std::slice::from_ref(*prefix)));
        }
    }
    // In restricted sandboxes, do not prompt for non-escalated,
    // non-dangerous commands; let the sandbox enforce restrictions without a user prompt.
    json!({
        "dangerous": dangerous,
        "bypass_sandbox": approved,
        "prompt": dangerous || (mode.requests_sandbox_override() && !approved),
        "prefix_rule": prefix_rule,
    })
}
