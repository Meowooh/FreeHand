//! Reuse Codex's tool descriptions, parameter names and schemas at the pinned revision.
//! The Freehand host has one local environment and uses direct tools (no code-mode VM).

use anyhow::Result;
use codex_guardian_reviewer::reviewer_tool_policy;
use codex_tools::{ToolName, create_tools_json_for_responses_api};
use serde_json::{Value, json};

const LEGACY_ENVIRONMENT_ID_DESCRIPTION: &str =
    "Environment id from <environment_context>. Omit to use the primary environment.";
const ENVIRONMENT_ID_DESCRIPTION: &str =
    "ID from <environment_context>. Required when more than one environment is attached.";

// Codex core keeps these handlers private. Build their original specifications without
// linking its conversation engine or installing a second tool runtime.
mod unified_exec {
    #[derive(Clone, Copy, Default)]
    pub(super) struct ExecCommandHandlerOptions {
        pub exec_permission_approvals_enabled: bool,
        pub environment_id_description: Option<&'static str>,
        pub include_windows_shell_guidance: bool,
        pub has_powershell: bool,
    }
}
#[allow(dead_code)]
#[path = "../../upstream/codex-rs/core/src/tools/handlers/shell_spec.rs"]
mod shell_spec;
#[path = "../../upstream/codex-rs/core/src/tools/handlers/view_image_spec.rs"]
mod view_image_spec;

pub fn catalog() -> Result<Value> {
    use shell_spec::{ShellToolContext::Direct, create_exec_command_tool, create_write_stdin_tool};
    use unified_exec::ExecCommandHandlerOptions;

    let shell = |allow| {
        create_exec_command_tool(
            ExecCommandHandlerOptions {
                exec_permission_approvals_enabled: allow,
                ..Default::default()
            },
            Direct,
        )
    };
    let mut exec = serde_json::to_value(shell(
        codex_features::Feature::ExecPermissionApprovals.default_enabled(),
    ))?;
    let properties = exec["parameters"]["properties"].as_object_mut().unwrap();
    properties.retain(|key, _| {
        matches!(
            key.as_str(),
            "sandbox_permissions" | "additional_permissions" | "justification" | "prefix_rule"
        )
    });
    let policy = reviewer_tool_policy();
    let mut tools = create_tools_json_for_responses_api(&[
        shell(policy.expose_additional_permissions),
        create_write_stdin_tool(Direct),
        view_image_spec::create_view_image_tool(view_image_spec::ViewImageToolOptions {
            can_request_original_image_detail: false,
            unified_image_budget: false,
            environment_id_description: None,
        }),
    ])?;
    // core/src/tools/handlers/environment_info.rs depends on the host's live TurnContext.
    tools.push(json!({
        "type":"function", "name":"environment_info", "strict":false,
        "description":"Returns the environment's status, cwd, shell and permissions.",
        "parameters":{"type":"object","properties":{"environment_id":{"type":"string"}},
            "required":["environment_id"],"additionalProperties":false}
    }));
    tools.retain(|t| policy.allows(&ToolName::plain(t["name"].as_str().unwrap())));
    Ok(json!({
        "tools":tools, "approval_parameters":properties,
        "timeout":codex_guardian_reviewer::REVIEW_TIMEOUT.as_secs(),
        "schema":codex_guardian_reviewer::guardian_output_schema(None)
    }))
}
