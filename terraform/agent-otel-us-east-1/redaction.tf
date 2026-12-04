# What the collector never stores (config/otelcol.yaml.tftpl). RE2 syntax, inside OTTL strings: no
# backslashes or double quotes (a literal dot is [.]).
locals {
  # Attribute keys that carry content: Claude Code (prompt, prompt_text, user_prompt, response; redacted by
  # Claude Code unless OTEL_LOG_USER_PROMPTS is set), Codex (prompt, arguments, output), the OTel GenAI
  # conventions (gen_ai.*), and generic names. Exact matches only, so prompt.id, prompt_length and the token
  # counts stay.
  content_keys = join("", [
    "(?i)^(",
    "prompt|prompt_text|user_prompt|system_prompt|instructions|response|completion|content|message|messages",
    "|arguments|input|output|tool_input|tool_output|tool_parameters|user[.]email|enduser[.]id",
    "|gen_ai[.](prompt|completion|input[.]messages|output[.]messages|system_instructions|tool[.]call[.]arguments|tool[.]call[.]result|tool[.]definitions)([.].*)?",
    "|llm[.](input|output)_messages([.].*)?",
    ")$",
  ])

  # Personal identifiers on resources and metric points (the account and user IDs are pseudonymous: kept).
  identity_keys = "(?i)^(user[.]email|enduser[.]id)$"

  # Values replaced by <redacted-secret> wherever they appear in a string: AWS access key IDs, GitHub,
  # Anthropic/OpenAI and Slack tokens, PEM private keys, HTTP credentials, and key=value secrets.
  secret_pattern = join("|", [
    "(AKIA|ASIA)[A-Z0-9]{16}",
    "gh[pousr]_[A-Za-z0-9]{36,}",
    "github_pat_[A-Za-z0-9_]{22,}",
    "sk-[A-Za-z0-9_-]{20,}",
    "xox[abprs]-[A-Za-z0-9-]{10,}",
    "-----BEGIN [A-Z ]*PRIVATE KEY-----",
    "(?i:bearer|basic) [A-Za-z0-9._~+/=-]{16,}",
    "(?i:password|passwd|secret|api_?key|access_?token)[[:space:]]*[:=][[:space:]]*[^[:space:],;]{6,}",
  ])
}
