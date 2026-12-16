from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    aws_region: str = "us-west-2"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    sqs_queue_url: str = ""
    sqs_queue_url_resub: str = ""
    sqs_queue_url_iv: str = ""
    sqs_queue_url_eob: str = ""
    sqs_queue_url_denials: str = ""
    sqs_queue_url_priority: str = ""
    sqs_queue_url_reminders: str = ""
    sqs_queue_url_posting: str = ""
    sqs_queue_url_encounters: str = ""
    sqs_queue_url_claimlogs: str = ""
    s3_bucket_name: str = ""
    ecw_login_url: str = "https://eclinicalworks.com/login"
    secrets_manager_prefix: str = "prod/helixona/"

    # Bot role: which task family this process consumes. Each role is a
    # separate systemd unit with its own X display, noVNC port and browser
    # profile, so the three never share a session:
    #
    #   role             unit                   display  noVNC  queue
    #   submissions      helixona-agent         :99      6080   sqs_queue_url
    #   resubmissions    helixona-agent-resub   :100     6081   sqs_queue_url_resub
    #   eob              helixona-agent-eob     :102     6083   sqs_queue_url_eob
    #   denials          helixona-agent-denials :103     6084   sqs_queue_url_denials
    #   priority         helixona-agent-priority :104    6085   sqs_queue_url_priority
    #   reminders        helixona-agent-reminders :105   6086   sqs_queue_url_reminders
    #   posting          helixona-agent-posting  :106    6087   sqs_queue_url_posting
    #   encounters       helixona-agent-encounters :107  6088   sqs_queue_url_encounters
    #   claimlogs        helixona-agent-claimlogs :108   6089   sqs_queue_url_claimlogs   (prepared, not installed)
    #
    # Each also has a name that says what it does, in the clinic's own words —
    # Intake, Follow-up, Remittance, Denials — kept with the dashboard's BOT_ROUTING,
    # which is where people see it.
    bot_role: str = "submissions"

    # Browser config
    headless_browser: bool = True
    
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

settings = Settings()
