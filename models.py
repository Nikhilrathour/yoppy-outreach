import datetime
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy import String, Text, DateTime, ForeignKey, Boolean

class Base(DeclarativeBase):
    pass

db = SQLAlchemy(model_class=Base)

class Settings(db.Model):
    __tablename__ = 'settings'

    id: Mapped[int] = mapped_column(primary_key=True)
    product_name: Mapped[str | None] = mapped_column(String(255))
    product_description: Mapped[str | None] = mapped_column(Text)
    target_audience: Mapped[str | None] = mapped_column(Text)
    website_domain: Mapped[str | None] = mapped_column(String(255))
    target_country: Mapped[str | None] = mapped_column(String(5), default="us")
    gemini_api_key: Mapped[str | None] = mapped_column(String(255))
    serper_api_key: Mapped[str | None] = mapped_column(String(255))
    hunter_api_key: Mapped[str | None] = mapped_column(String(255))
    base_email_template: Mapped[str | None] = mapped_column(Text)

    # Call to Action
    call_to_action_type: Mapped[str | None] = mapped_column(String(50), default="email_reply")
    call_to_action_url: Mapped[str | None] = mapped_column(String(500))

    # Outreach Priority & Channel Routing
    outreach_priority: Mapped[str] = mapped_column(String(50), default="email_first")  # 'email_first', 'form_first', 'form_only'

    # Form Filling Details
    form_first_name: Mapped[str | None] = mapped_column(String(100))
    form_last_name: Mapped[str | None] = mapped_column(String(100))
    form_email: Mapped[str | None] = mapped_column(String(255))
    form_phone: Mapped[str | None] = mapped_column(String(50))
    form_only_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    base_contact_form_template: Mapped[str | None] = mapped_column(Text)

    # Autopilot Mode
    autopilot_mode: Mapped[bool] = mapped_column(Boolean, default=False)
    autopilot_interval_minutes: Mapped[int] = mapped_column(default=15)

    # Meta / Instagram Integration
    meta_verify_token: Mapped[str | None] = mapped_column(String(255))

    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc))

class Campaign(db.Model):
    __tablename__ = 'campaigns'

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    target_keywords: Mapped[str] = mapped_column(Text, nullable=False)
    data_source: Mapped[str] = mapped_column(String(50), default="BOTH")  # 'BOTH', 'SEARCH', or 'MAPS'
    keyword_variations: Mapped[str | None] = mapped_column(Text)  # JSON array of AI-generated variations
    current_variation_index: Mapped[int] = mapped_column(default=0)  # which variation we're currently searching
    status: Mapped[str] = mapped_column(String(50), default="ACTIVE")
    last_search_page: Mapped[int] = mapped_column(default=1)
    last_maps_page: Mapped[int] = mapped_column(default=0)  # 0 = not yet searched Maps for this variation
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    prospects: Mapped[list["Prospect"]] = relationship(back_populates="campaign", cascade="all, delete-orphan")

class EmailAccount(db.Model):
    __tablename__ = 'email_accounts'
    id: Mapped[int] = mapped_column(primary_key=True)
    email_address: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    account_type: Mapped[str] = mapped_column(String(50), default='SMTP') # 'SMTP' or 'GMAIL_OAUTH'

    # SMTP Fields
    smtp_server: Mapped[str | None] = mapped_column(String(255))
    smtp_port: Mapped[int | None] = mapped_column(default=587)
    smtp_username: Mapped[str | None] = mapped_column(String(255))
    smtp_password: Mapped[str | None] = mapped_column(String(255))

    # OAuth Fields
    oauth_access_token: Mapped[str | None] = mapped_column(Text)
    oauth_refresh_token: Mapped[str | None] = mapped_column(Text)
    oauth_token_uri: Mapped[str | None] = mapped_column(String(255))
    oauth_client_id: Mapped[str | None] = mapped_column(String(255))
    oauth_client_secret: Mapped[str | None] = mapped_column(String(255))

    # Sending Limits
    daily_limit: Mapped[int] = mapped_column(default=30)
    emails_sent_today: Mapped[int] = mapped_column(default=0)
    last_sent_date: Mapped[datetime.date | None] = mapped_column(db.Date)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    sent_emails: Mapped[list["Email"]] = relationship(back_populates="sender_account", cascade="all, delete-orphan")

class Prospect(db.Model):
    __tablename__ = 'prospects'

    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey('campaigns.id'), index=True)
    campaign: Mapped["Campaign"] = relationship(back_populates="prospects")

    website_url: Mapped[str | None] = mapped_column(String(2048))
    business_name: Mapped[str | None] = mapped_column(String(255))
    contact_email: Mapped[str | None] = mapped_column(String(255))
    phone_number: Mapped[str | None] = mapped_column(String(50))
    address: Mapped[str | None] = mapped_column(String(500))
    matched_keyword: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(50), default='AI_PROSPECTED')  # AI_PROSPECTED, MAPS, or CSV_IMPORT
    intent_score: Mapped[int | None] = mapped_column(db.Integer)

    scraped_content: Mapped[str | None] = mapped_column(Text)
    research_brief: Mapped[str | None] = mapped_column(Text)
    last_reply_message: Mapped[str | None] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(50), default="PENDING", index=True)
    form_submitted_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc))

    emails: Mapped[list["Email"]] = relationship(back_populates="prospect", cascade="all, delete-orphan")

class Email(db.Model):
    __tablename__ = 'emails'

    id: Mapped[int] = mapped_column(primary_key=True)
    prospect_id: Mapped[int] = mapped_column(ForeignKey('prospects.id'), nullable=False, index=True)
    sender_account_id: Mapped[int | None] = mapped_column(ForeignKey('email_accounts.id'))
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    sequence_step: Mapped[int] = mapped_column(default=1)
    status: Mapped[str] = mapped_column(String(50), default="PENDING_APPROVAL", index=True)
    scheduled_for: Mapped[datetime.datetime | None] = mapped_column(DateTime, index=True)
    sent_at: Mapped[datetime.datetime | None] = mapped_column(DateTime)
    opened_at: Mapped[datetime.datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))
    updated_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), onupdate=lambda: datetime.datetime.now(datetime.timezone.utc))

    prospect: Mapped["Prospect"] = relationship(back_populates="emails")
    sender_account: Mapped["EmailAccount"] = relationship(back_populates="sent_emails")

class Account(db.Model):
    __tablename__ = 'accounts'

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token: Mapped[str | None] = mapped_column(Text)
    expiry_date: Mapped[int | None] = mapped_column()
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

class InstagramAccount(db.Model):
    __tablename__ = 'instagram_accounts'

    id: Mapped[int] = mapped_column(primary_key=True)
    page_id: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    instagram_business_account_id: Mapped[str | None] = mapped_column(String(100))
    access_token: Mapped[str] = mapped_column(Text, nullable=False)
    account_name: Mapped[str | None] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    messages: Mapped[list["InstagramMessage"]] = relationship(back_populates="instagram_account", cascade="all, delete-orphan")

class InstagramMessage(db.Model):
    __tablename__ = 'instagram_messages'

    id: Mapped[int] = mapped_column(primary_key=True)
    instagram_account_id: Mapped[int] = mapped_column(ForeignKey('instagram_accounts.id'), nullable=False, index=True)

    sender_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True) # The Instagram Scoped ID of the user
    recipient_id: Mapped[str] = mapped_column(String(100), nullable=False)

    message_text: Mapped[str] = mapped_column(Text, nullable=False)
    direction: Mapped[str] = mapped_column(String(10), default="INBOUND") # INBOUND or OUTBOUND
    message_id: Mapped[str | None] = mapped_column(String(255), unique=True) # Meta's message ID

    timestamp: Mapped[datetime.datetime] = mapped_column(DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc))

    instagram_account: Mapped["InstagramAccount"] = relationship(back_populates="messages")
