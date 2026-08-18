-- These indexes have no current command consumer and would add avoidable work
-- while Stage 4 populates registration and segment fields in bulk. Recreate
-- workload-specific replacements only after enrichment is complete.
DROP INDEX lte_player_player_observation_idx;
DROP INDEX lte_player_segment_idx;
