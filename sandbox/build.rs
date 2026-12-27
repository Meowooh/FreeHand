//! Codex keeps some of its local execution API private to core. Compile the
//! upstream definitions by symbol, without patching the checkout or bringing
//! up a second agent. Missing symbols fail here, never in a live approval.
use quote::{ToTokens, quote};
use std::{env, fs, path::PathBuf};
use syn::{ImplItem, Item, Type};

fn extract(path: &str, symbols: &str) -> String {
    let file = format!("../upstream/codex-rs/{path}.rs");
    println!("cargo:rerun-if-changed={file}");
    let source = syn::parse_file(&fs::read_to_string(&file).unwrap()).unwrap();
    let mut out = String::new();
    for name in symbols.split_whitespace() {
        let tokens = source
            .items
            .iter()
            .find_map(|item| match item {
                Item::Struct(s) if s.ident == name => Some(s.to_token_stream()),
                Item::Enum(s) if s.ident == name => Some(s.to_token_stream()),
                Item::Const(s) if s.ident == name => Some(s.to_token_stream()),
                Item::Static(s) if s.ident == name => Some(s.to_token_stream()),
                Item::Fn(s) if s.sig.ident == name => Some(s.to_token_stream()),
                Item::Impl(block) => {
                    let Type::Path(ty) = block.self_ty.as_ref() else {
                        return None;
                    };
                    let (owner, member) = name.split_once("::")?;
                    if !ty.path.is_ident(owner) {
                        return None;
                    }
                    if member == "*" && block.trait_.is_none() {
                        return Some(block.to_token_stream());
                    }
                    if let Some((_, id, _)) = &block.trait_
                        && id.is_ident(member)
                    {
                        return Some(block.to_token_stream());
                    }
                    block.items.iter().find_map(|it| match it {
                        ImplItem::Fn(f) if f.sig.ident == member => Some(quote! {impl #ty { #f }}),
                        _ => None,
                    })
                }
                _ => None,
            })
            .unwrap_or_else(|| panic!("missing Codex symbol {name} in {file}"));
        // Some parts of the upstream structs belong only to the full interactive session.
        out.push_str("#[allow(dead_code)] ");
        out.push_str(&tokens.to_string());
        out.push('\n');
    }
    out
}

fn main() {
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let emit = |name: &str, text: String| fs::write(out.join(format!("{name}.rs")), text).unwrap();
    emit(
        "prefixes",
        extract("core/src/exec_policy", "BANNED_PREFIX_SUGGESTIONS"),
    );
    emit(
        "review_status",
        extract(
            "tui/src/chatwidget/status_state",
            "StatusIndicatorState PendingGuardianReviewStatus PendingGuardianReviewStatusEntry
             PendingGuardianReviewStatus::*",
        ),
    );
    emit("exec", extract("core/src/unified_exec/mod",
        "MIN_YIELD_TIME_MS WINDOWS_INITIAL_EXEC_YIELD_TIME_FLOOR_MS MIN_EMPTY_YIELD_TIME_MS MAX_YIELD_TIME_MS
         DEFAULT_MAX_BACKGROUND_TERMINAL_TIMEOUT_MS DEFAULT_MAX_OUTPUT_TOKENS MAX_UNIFIED_EXEC_PROCESSES
         UNIFIED_EXEC_OUTPUT_MAX_BYTES UNIFIED_EXEC_OUTPUT_MAX_TOKENS clamp_yield_time resolve_max_tokens
         generate_chunk_id ProcessIdReservation ProcessIdReservation::* ProcessIdReservation::Drop
         ProcessStore ProcessStore::* UnifiedExecProcessManager UnifiedExecProcessManager::new
         UnifiedExecProcessManager::Default")
        + &extract("core/src/unified_exec/process_manager",
        "UNIFIED_EXEC_ENV apply_unified_exec_env INTERRUPT POST_EXIT_CLOSE_WAIT_CAP
         FORCE_DETERMINISTIC_PROCESS_IDS should_use_deterministic_process_ids
         UnifiedExecProcessManager::reserve_process_id
         UnifiedExecProcessManager::collect_output_until_deadline UnifiedExecProcessManager::wait_while_paused
         UnifiedExecProcessManager::wait_for_pause_change")
        + &extract("core/src/tools/handlers/unified_exec",
        "ExecCommandArgs ExecCommandWorkdirArgs ResolvedCommand get_command
         default_exec_yield_time_ms default_write_stdin_yield_time_ms default_tty")
        + &extract("core/src/tools/context", "ExecCommandToolOutput ExecCommandToolOutput::*"));
    emit(
        "stdin",
        extract(
            "core/src/tools/handlers/unified_exec/write_stdin",
            "WriteStdinArgs",
        ),
    );
    emit(
        "environment",
        extract(
            "core/src/environment_selection",
            "EnvironmentStatus EnvironmentStatus::as_str",
        ) + &extract(
            "core/src/context/world_state/environment",
            "EnvironmentState",
        ) + &extract(
            "core/src/tools/handlers/environment_info",
            "TOOL_NAME EnvironmentInfoHandler EnvironmentInfoHandler::spec EnvironmentInfoArgs",
        ) + &extract("core/src/tools/handlers/view_image", "ViewImageArgs"),
    );
}
