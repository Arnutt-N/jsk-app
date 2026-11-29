import enum

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    literal_column,
    text,
)
from sqlalchemy.orm import relationship

from app.core.email import EMAIL_WHITESPACE_SQL
from app.db.base import Base


class UserRole(str, enum.Enum):
    """Application-wide user roles.

    Hierarchy (ordered by privilege, highest first):
      SUPER_ADMIN -> Owner-level: all permissions, can edit permission settings.
      ADMIN       -> Office-level: all operational permissions, can edit permission settings.
      DIRECTOR    -> Director (ผู้อำนวยการ): supervisor of HEAD/AGENT staff.
      HEAD        -> Head of section (หัวหน้าฝ่าย): supervises AGENT staff.
      AGENT       -> Front-line officer (เจ้าหน้าที่): processes assigned work.
      VIEWER      -> Read-only observer (ผู้ชม): menus 1-5 GET only, every
                     write denied. In no MANAGE/access key except view_reports;
                     read access elsewhere comes only from explicit *_or_viewer
                     gates on allow-listed GET routes.
      USER        -> End user (LIFF / public): submits requests only.

    DIRECTOR and HEAD share the same default permissions as ADMIN for
    request workflow actions (assign, self-assign) but cannot edit
    permission settings (only SUPER_ADMIN/ADMIN can).
    """

    SUPER_ADMIN = "SUPER_ADMIN"
    ADMIN = "ADMIN"
    DIRECTOR = "DIRECTOR"
    HEAD = "HEAD"
    AGENT = "AGENT"
    VIEWER = "VIEWER"
    USER = "USER"

class ChatMode(str, enum.Enum):
    BOT = "BOT"
    HUMAN = "HUMAN"

class FriendStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    BLOCKED = "BLOCKED"
    DELETED = "DELETED"

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    line_user_id_hash = Column(String(64), unique=True, index=True, nullable=True)
    line_user_id_encrypted = Column(Text, nullable=True)
    line_key_version = Column(Integer, nullable=False, default=1, server_default="1")
    username = Column(String, unique=True, index=True, nullable=True)     # For Admins
    email = Column(String, nullable=True)
    hashed_password = Column(String, nullable=True)
    
    display_name = Column(String, nullable=True)
    picture_url = Column(String, nullable=True)
    
    role = Column(Enum(UserRole), default=UserRole.USER)
    is_active = Column(Boolean, default=True)
    
    # Organization (For Admins/Agents)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=True)
    organization = relationship("Organization", back_populates="users")

    # Chat State
    chat_mode = Column(Enum(ChatMode), default=ChatMode.BOT)

    # Friend Status (For LINE Users) -- FriendStatus enum defined above; Column kept as String to avoid migration
    friend_status = Column(String, nullable=True, default="ACTIVE")
    friend_since = Column(DateTime(timezone=True), nullable=True)
    last_message_at = Column(DateTime(timezone=True), nullable=True)
    profile_updated_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    __table_args__ = (
        Index(
            "uq_users_email_lower",
            func.lower(func.btrim(email, literal_column(EMAIL_WHITESPACE_SQL))),
            unique=True,
            postgresql_where=text("email IS NOT NULL"),
        ),
    )

    requests = relationship("ServiceRequest", back_populates="requester", foreign_keys="ServiceRequest.requester_id")
    assigned_requests = relationship("ServiceRequest", back_populates="assignee", foreign_keys="ServiceRequest.assigned_agent_id")
    bookings = relationship("Booking", back_populates="user", foreign_keys="Booking.user_id")
    chat_sessions = relationship("ChatSession", back_populates="operator", foreign_keys="ChatSession.operator_id")
    audit_logs = relationship("AuditLog", back_populates="admin")
    tags = relationship("Tag", secondary="user_tags", back_populates="users", overlaps="tag_links,user_links,user,tag")
    tag_links = relationship(
        "UserTag",
        back_populates="user",
        cascade="all, delete-orphan",
        overlaps="tags,users,tag",
    )
