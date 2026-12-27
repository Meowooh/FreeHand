//! Freehand supplies journal records and a shell action. Codex prepares the review.
//! Upstream source and license are identified in THIRD_PARTY_NOTICES.md.
use anyhow::{Result, ensure};
use codex_guardian_context::{
    ContextProfile, GuardianRootMessage, SectionInput, TranscriptCursor, TranscriptMode,
    default_registry, render_verified_answer,
};
use codex_guardian_reviewer::{
    GuardianApprovalRequest, GuardianNetworkAccessTrigger, GuardianReviewResponse,
    build_guardian_planned_action, compose_guardian_prompt, guardian_followup_review_reminder,
    guardian_output_contract_prompt, reviewer_instructions,
};
use codex_protocol::TranscriptFormat;
use codex_protocol::approvals::NetworkApprovalProtocol;
use codex_protocol::models::{AdditionalPermissionProfile, ResponseItem, SandboxPermissions};
use codex_protocol::user_input::UserInput;
use codex_utils_path_uri::PathUri;
use serde::Deserialize;
use serde_json::{Value, json};
use std::path::PathBuf;

#[allow(dead_code)]
mod footer {
    include!(concat!(env!("OUT_DIR"), "/review_status.rs"));
}

pub fn status(details: Vec<String>) -> Result<Value> {
    let mut pending = footer::PendingGuardianReviewStatus::default();
    for (i, detail) in details.into_iter().enumerate() {
        pending.start_or_update(i.to_string(), detail);
    }
    let status = pending
        .status_indicator_state()
        .ok_or_else(|| anyhow::anyhow!("missing action"))?;
    Ok(
        json!({"kind":"review","header":status.header,"details":status.details,
              "details_max_lines":status.details_max_lines}),
    )
}

const POLICY: &str = include_str!("../../upstream/codex-rs/prompts/templates/guardian/policy.md");
const TEMPLATE: &str =
    include_str!("../../upstream/codex-rs/prompts/templates/guardian/policy_template.md");

#[derive(Clone, Deserialize)]
pub struct Input {
    pub messages: Vec<(String, String)>,
    cwd: PathBuf,
    command: String,
    #[serde(default)]
    sandbox_permissions: SandboxPermissions,
    additional_permissions: Option<AdditionalPermissionProfile>,
    justification: Option<String>,
    network: Option<Network>,
    #[serde(flatten)]
    pub config: Config,
    #[serde(default)]
    pub omitted: bool,
    session_id: String,
}

#[derive(Clone, Default, Deserialize)]
pub struct Config {
    policy: Option<String>,
    policy_template: Option<String>,
}

#[derive(Clone, Deserialize)]
struct Network {
    host: String,
    port: u16,
    protocol: NetworkApprovalProtocol,
}

pub fn parse(text: &str) -> Result<Value> {
    let response = GuardianReviewResponse::new(text.to_owned(), None);
    Ok(serde_json::to_value(
        response
            .assessment()
            .map_err(|_| anyhow::anyhow!("invalid assessment"))?,
    )?)
}

pub fn prepare(input: Input) -> Result<Value> {
    let parent = input.session_id.clone();
    Ok(prepare_turn(input, None, false, &parent)?.0)
}

pub fn prepare_turn(
    input: Input,
    cursor: Option<TranscriptCursor>,
    reminder: bool,
    parent: &str,
) -> Result<(Value, TranscriptCursor)> {
    let mut history: Vec<ResponseItem> = Vec::new();
    let mut answers = Vec::new();
    for (index, (role, text)) in input.messages.into_iter().enumerate() {
        let kind = match role.as_str() {
            "user" => "input_text",
            "assistant" => "output_text",
            "answer" => {
                let response = codex_history::VerifiedAnswer {
                    turn_id: input.session_id.clone(),
                    call_id: format!("question-{index}"),
                    questions: serde_json::from_str(&text)?,
                };
                answers.push(
                    render_verified_answer(&response)
                        .unwrap_or_else(|| GuardianRootMessage::IncompleteVerifiedAnswers.render())
                        .into(),
                );
                continue;
            }
            "bash" => {
                let item: Value = serde_json::from_str(&text)?;
                let call_id = format!("shell-{index}");
                let arguments = json!({"cmd": item["cmd"]});
                let result = json!({"exit_code":item["exit_code"],"killed":item["killed"]});
                history.push(serde_json::from_value(json!({
                    "type":"function_call", "call_id":call_id, "name":"exec_command",
                    "arguments":arguments.to_string(),
                }))?);
                history.push(serde_json::from_value(json!({
                    "type":"function_call_output", "call_id":call_id, "output":result.to_string(),
                }))?);
                continue;
            }
            _ => anyhow::bail!("unsupported journal role"),
        };
        history.push(serde_json::from_value(json!({
            "type":"message","role":role,"content":[{"type":kind,"text":text}]
        }))?);
    }
    let cwd = PathUri::from_host_native_path(&input.cwd)?;
    let command = crate::shell_command(&input.command);
    let environment_id = "local".to_owned();
    let id = input.session_id.clone();
    let request = match input.network {
        Some(network) => {
            let scheme = match network.protocol {
                NetworkApprovalProtocol::Http => "http",
                NetworkApprovalProtocol::Https => "https",
                NetworkApprovalProtocol::Socks5Tcp => "socks5_tcp",
                NetworkApprovalProtocol::Socks5Udp => "socks5_udp",
            };
            GuardianApprovalRequest::NetworkAccess {
                id: id.clone(),
                turn_id: input.session_id.clone(),
                environment_id,
                target: format!("{scheme}://{}:{}", network.host, network.port),
                host: network.host,
                port: network.port,
                protocol: network.protocol,
                trigger: Some(GuardianNetworkAccessTrigger {
                    call_id: id,
                    tool_name: "exec_command".into(),
                    command,
                    cwd,
                    sandbox_permissions: input.sandbox_permissions,
                    additional_permissions: input.additional_permissions,
                    justification: input.justification,
                    tty: Some(false),
                }),
            }
        }
        None => GuardianApprovalRequest::ExecCommand {
            id,
            environment_id,
            command,
            guardian_cwd: cwd.clone().into(),
            cwd,
            sandbox_permissions: input.sandbox_permissions,
            additional_permissions: input.additional_permissions,
            justification: input.justification,
            tty: false,
        },
    };
    let mut profile = ContextProfile::synchronous();
    profile.transcript_format = TranscriptFormat::Json;
    let action = build_guardian_planned_action(&request, None, None, None)?;
    let sections = default_registry().prepare(&SectionInput {
        target: profile.target,
        history: &history,
        transcript: &profile.transcript,
        planned_action: Some(&action),
        is_selected_exec_output: None,
        root_conversation: &[],
        root_conversation_candidates: None,
        trusted_user_answers: &answers,
        permissions: None,
        previous_reviews: None,
        trusted_tool: None,
        trusted_skill_paths: &[],
        images: None,
        node_repl: None,
    })?;
    let prompt = compose_guardian_prompt(
        sections,
        &profile,
        cursor.map_or(TranscriptMode::Full, |cursor| TranscriptMode::Delta {
            cursor,
        }),
        0,
        parent,
        0,
    )?;
    let mut content = Vec::new();
    if input.omitted {
        content
            .push(json!({"type":"input_text","text":"Some conversation entries were omitted.\n"}));
    }
    for item in prompt.context.into_user_inputs()? {
        let UserInput::Text { text, .. } = item else {
            anyhow::bail!("unexpected context content")
        };
        content.push(json!({"type":"input_text","text":text}));
    }
    ensure!(!content.is_empty(), "missing approval evidence");
    let mut items = Vec::new();
    if reminder {
        items.push(json!({"type":"message","role":"developer","content":[
            {"type":"input_text","text":guardian_followup_review_reminder(None)}]}));
    }
    items.push(json!({"type":"message","role":"user","content":content}));
    Ok((
        json!({"instructions":instructions(input.config),"input":items}),
        prompt.transcript_cursor,
    ))
}

pub fn instructions(config: Config) -> String {
    let policy = config.policy.filter(|v| !v.trim().is_empty());
    let template = config
        .policy_template
        .filter(|t| t.contains("{{ tenant_policy_config }}"));
    reviewer_instructions(
        TranscriptFormat::Json,
        policy.as_deref().unwrap_or(POLICY),
        None,
        template.as_deref().unwrap_or(TEMPLATE),
        &guardian_output_contract_prompt(None),
        None,
    )
}
