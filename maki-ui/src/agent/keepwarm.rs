use std::time::Duration;

use maki_providers::Message;

/// Below this a cold prefill costs about as much as keeping the entry warm.
const WARM_MIN_PROMPT_TOKENS: u32 = 8_192;

/// How long an idle stretch stays warm when the model's prices say nothing
/// (subscription plans, local models).
const WARM_COVERAGE: Duration = Duration::from_secs(10 * 60);

/// Ceiling on pings per idle stretch, whatever the prices say. Bounds spend
/// when a session sits open unattended.
const WARM_MAX_PINGS: u32 = 20;

/// Consecutive misses before the stretch stands down. The first miss after a
/// busy stretch only means the TTL lapsed; the next ping rewrites the cache
/// and the one after hits.
pub(super) const WARM_MAX_MISSES: u32 = 2;

const WARM_PROMPT: &str = "[keep-alive] Automated cache refresh, not a task. Reply with: ok";

/// What one `keep_warm` attempt did.
pub(super) enum WarmOutcome {
    /// A request went out; the value is what it read back from the cache,
    /// `0` meaning the provider served it cold.
    Sent(u32),
    /// A request went out but no usage came back. It still counts toward the
    /// budget, so a dead provider cannot ping forever.
    Failed,
    /// Nothing went out this stretch: stand down until the next run.
    StandDown,
}

/// Whether the idle timer may arm another ping: keep-warm on, budget left,
/// and nothing that stood the stretch down.
pub(super) fn warm_scheduled(enabled: bool, pings: u32, budget: u32, stop: bool) -> bool {
    enabled && !stop && pings < budget
}

/// Pings one idle stretch may send. Each ping re-reads the conversation at
/// the cached-input price, so once they add up to what a single uncached
/// re-read costs, letting the cache lapse is the cheaper side request.
pub(super) fn warm_budget(input_price: f64, cached_price: f64, interval: Duration) -> u32 {
    let cap = if input_price > 0.0 && cached_price > 0.0 {
        ((input_price / cached_price) as u32).saturating_sub(1)
    } else {
        (WARM_COVERAGE.as_secs() / interval.as_secs()) as u32
    };
    cap.clamp(1, WARM_MAX_PINGS)
}

pub(super) fn warm_due(prompt_tokens: u32) -> bool {
    prompt_tokens >= WARM_MIN_PROMPT_TOKENS
}

/// The ping replays the conversation verbatim plus one user turn (providers
/// require the last message to be a user turn). The extra turn never enters
/// the real history, so the next real request's prefix - the part the cache
/// actually holds - matches what this request read.
pub(super) fn warm_messages(snapshot: &[Message]) -> Vec<Message> {
    let mut messages = Vec::with_capacity(snapshot.len() + 1);
    messages.extend_from_slice(snapshot);
    messages.push(Message::user(WARM_PROMPT.into()));
    messages
}

#[cfg(test)]
mod tests {
    use super::*;
    use test_case::test_case;

    #[test]
    fn warm_messages_appends_the_ping_without_touching_the_snapshot() {
        let snapshot = vec![Message::user("real prompt".into())];
        let messages = warm_messages(&snapshot);
        assert_eq!(messages.len(), 2);
        assert_eq!(snapshot.len(), 1);
        assert_eq!(messages[0].first_text_content(), Some("real prompt"));
        assert_eq!(
            messages.last().map(Message::first_text_content),
            Some(Some(WARM_PROMPT))
        );
    }

    #[test]
    fn warm_due_skips_small_prompts() {
        assert!(!warm_due(WARM_MIN_PROMPT_TOKENS - 1));
        assert!(warm_due(WARM_MIN_PROMPT_TOKENS));
    }

    #[test]
    fn warm_scheduled_stops_on_spent_budget_miss_or_disabled() {
        const BUDGET: u32 = 4;
        assert!(warm_scheduled(true, 0, BUDGET, false));
        assert!(warm_scheduled(true, BUDGET - 1, BUDGET, false));
        assert!(!warm_scheduled(true, BUDGET, BUDGET, false), "budget spent");
        assert!(!warm_scheduled(true, 0, BUDGET, true), "last ping missed");
        assert!(!warm_scheduled(false, 0, BUDGET, false), "keep-warm off");
    }

    #[test_case(1.40, 0.26, 180, 4; "pay_as_you_go_stops_short_of_a_reread")]
    #[test_case(3.0, 0.30, 180, 9; "tenfold_cache_discount")]
    #[test_case(0.06, 0.015, 180, 3; "small_prices_scale_too")]
    #[test_case(0.0, 0.0, 180, 3; "unpriced_keeps_the_stretch_warm_for_ten_minutes")]
    #[test_case(0.0, 0.0, 30, 20; "unpriced_at_the_old_interval_matches_the_old_budget")]
    #[test_case(0.0, 0.0, 600, 1; "unpriced_never_drops_to_zero")]
    #[test_case(100.0, 0.001, 180, 20; "capped_however_cheap_the_cache")]
    #[test_case(0.10, 0.20, 180, 1; "cache_priced_above_input_still_gets_one_ping")]
    fn warm_budget_never_costs_more_than_one_reread(
        input: f64,
        cached: f64,
        interval_secs: u64,
        expected: u32,
    ) {
        assert_eq!(
            warm_budget(input, cached, Duration::from_secs(interval_secs)),
            expected
        );
    }
}
