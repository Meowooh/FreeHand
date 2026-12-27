//! Bridge a single Freehand conversation to Codex's reviewer pool. The owner
//! keeps its transport and credentials. Only evidence and verdicts cross the pipe.
use std::collections::HashMap;
use std::sync::{Arc, Mutex};

use anyhow::{Context, Result};
use codex_analytics::{
    GuardianReviewAnalyticsResult as Analytics, GuardianReviewSessionKind as Kind,
};
use codex_guardian_reviewer::{
    ConversationCheckpoint, ConversationState, GUARDIAN_REVIEWER_NAME, GuardianReviewResponse,
    GuardianReviewSessionOutcome as Outcome, REVIEW_TIMEOUT, ReviewDeadline, ReviewSessionResult,
    ReviewerPool, ReviewerRequest, ReviewerSession, ReviewerTasks, SessionDisposition,
    prompt_cache_key_override_for_review_session,
};
use codex_protocol::ThreadId;
use codex_protocol::protocol::{SessionSource, SubAgentSource};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::sync::oneshot;
use tokio::task::JoinHandle;
use tokio_util::sync::CancellationToken;

use crate::guardian::{self, Config, Input};

// Freehand can rewind, replace or page its journal. A cursor is usable only
// while the exact previously admitted evidence is still the beginning.
#[derive(Clone)]
struct History {
    messages: Vec<(String, String)>,
    omitted: bool,
}

struct Session {
    id: ThreadId,
    generation: u64,
    conversation: Mutex<ConversationState<History>>,
    cancellation: CancellationToken,
}

impl ReviewerSession for Session {
    type Setup = ();
    type Context = u64;
    type Snapshot = ConversationCheckpoint<History>;

    fn context(&self) -> &u64 {
        &self.generation
    }

    async fn snapshot(&self) -> Option<Self::Snapshot> {
        self.conversation.lock().unwrap().snapshot().cloned()
    }
}

struct Request {
    parent: ThreadId,
    facts: Input,
    deadline: ReviewDeadline,
    channel: Mutex<Option<(oneshot::Sender<Value>, oneshot::Receiver<Option<String>>)>>,
}

impl ReviewerRequest for Request {
    type Session = Session;

    fn setup(&self) -> Arc<()> {
        Arc::new(())
    }

    fn context(&self, previous: Option<&Session>) -> u64 {
        let Some(prior) = previous else {
            return 0;
        };
        let conversation = prior.conversation.lock().unwrap();
        let changed = conversation.snapshot().is_some_and(|snapshot| {
            let history = snapshot.history();
            self.facts.omitted != history.omitted
                || !self.facts.messages.starts_with(&history.messages)
        });
        prior.generation + u64::from(changed)
    }

    fn deadline(&self) -> ReviewDeadline {
        self.deadline
    }

    fn cancellation(&self) -> Option<&CancellationToken> {
        None
    }

    async fn run(&self, session: &Session, kind: Kind) -> ReviewSessionResult {
        let (started, answer) = self.channel.lock().unwrap().take().unwrap();
        let (cursor, count) = {
            let state = session.conversation.lock().unwrap();
            (state.cursor(), state.completed_review_count())
        };
        let mut result = ReviewSessionResult {
            outcome: Outcome::Aborted,
            disposition: SessionDisposition::Discard,
            analytics: Analytics::without_session(),
        };
        let Ok((prompt, next)) = guardian::prepare_turn(
            self.facts.clone(),
            cursor,
            count == 1,
            &self.parent.to_string(),
        ) else {
            return result;
        };
        if started
            .send(json!({"thread":session.id, "kind":kind, "count":count, "prompt":prompt}))
            .is_err()
        {
            return result;
        }
        let raw = tokio::select! {
            text = answer => match text {
                Ok(Some(raw)) => raw,
                _ => return result,
            },
            _ = session.cancellation.cancelled() => return result,
            _ = self.deadline.wait() => return result,
        };
        let response = GuardianReviewResponse::new(raw, None);
        if response.assessment().is_ok() && !matches!(kind, Kind::EphemeralForked) {
            let mut state = session.conversation.lock().unwrap();
            state.complete_review(next);
            state.commit_snapshot(History {
                messages: self.facts.messages.clone(),
                omitted: self.facts.omitted,
            });
            result.disposition = SessionDisposition::Reusable;
        }
        result.outcome = Outcome::Completed(Ok(Some(response)));
        result
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
enum Message {
    Prewarm,
    WarmupPrompt { config: Config },
    Start { facts: Box<Input> },
    Finish { id: u64, text: Option<String> },
}

struct Pending {
    answer: oneshot::Sender<Option<String>>,
    job: JoinHandle<Outcome>,
}

pub async fn serve() -> Result<()> {
    let source = SessionSource::SubAgent(SubAgentSource::Other(GUARDIAN_REVIEWER_NAME.into()));
    let parent = ThreadId::new();
    let cache_key = prompt_cache_key_override_for_review_session(&source, Some(parent));
    let pool = Arc::new(ReviewerPool::<Session>::new(
        Arc::new(ReviewerTasks::default()),
        |_, generation, _, snapshot, cancellation| {
            Box::pin(async move {
                Ok(Session {
                    id: ThreadId::new(),
                    generation,
                    cancellation,
                    conversation: Mutex::new(
                        snapshot.map(ConversationState::from).unwrap_or_default(),
                    ),
                })
            })
        },
    ));
    let mut input = BufReader::new(tokio::io::stdin()).lines();
    let mut output = tokio::io::stdout();
    let mut next_id = 0u64;
    let mut pending = HashMap::<u64, Pending>::new();
    while let Some(line) = input.next_line().await? {
        let reply = match serde_json::from_str(&line)? {
            Message::Prewarm => {
                pool.prewarm(Arc::new(()), 0).await?;
                let thread = pool.trunk().await.context("reviewer stopped")?.id;
                json!({"thread":thread,"cache_key":cache_key})
            }
            Message::WarmupPrompt { config } => {
                json!({"instructions":guardian::instructions(config),"input":[]})
            }
            Message::Start { facts } => {
                let (started, ready) = oneshot::channel();
                let (answer, receive) = oneshot::channel();
                let request = Request {
                    parent,
                    facts: *facts,
                    deadline: ReviewDeadline::from_timeout(Some(REVIEW_TIMEOUT)),
                    channel: Mutex::new(Some((started, receive))),
                };
                let host = Arc::clone(&pool);
                let job = tokio::spawn(async move { host.review(request).await.0 });
                let mut reply = ready.await.context("cannot prepare reviewer")?;
                next_id += 1;
                pending.insert(next_id, Pending { answer, job });
                reply["id"] = json!(next_id);
                reply["cache_key"] = json!(cache_key);
                reply
            }
            Message::Finish { id, text } => {
                let item = pending.remove(&id).context("expired reviewer")?;
                let _ = item.answer.send(text);
                json!({"assessment":item.job.await?.into_assessment().ok()})
            }
        };
        let mut bytes = serde_json::to_vec(&reply)?;
        bytes.push(b'\n');
        output.write_all(&bytes).await?;
        output.flush().await?;
    }
    for (_, item) in pending {
        item.job.abort();
    }
    pool.shutdown().await;
    Ok(())
}
