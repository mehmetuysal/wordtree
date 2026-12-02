import json
from datetime import datetime, timezone

from flask_login import UserMixin
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session
from werkzeug.security import check_password_hash, generate_password_hash

from .extensions import db, login_manager

ROLE_ADMIN = "admin"
ROLE_EDITOR = "editor"
ROLES = (ROLE_ADMIN, ROLE_EDITOR)


def utcnow():
    return datetime.now(timezone.utc)


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False, index=True)
    email = db.Column(db.String(255), unique=True, nullable=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(16), nullable=False, default=ROLE_EDITOR)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    def set_password(self, raw):
        self.password_hash = generate_password_hash(raw)

    def check_password(self, raw):
        return check_password_hash(self.password_hash, raw)

    @property
    def is_admin(self):
        return self.role == ROLE_ADMIN

    @property
    def is_active(self):
        return self.active

    def to_dict(self):
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "role": self.role,
            "active": self.active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))


class Level(db.Model):
    __tablename__ = "levels"

    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.Integer, unique=True, nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False, default="")
    moves = db.Column(db.Integer, nullable=False, default=30)
    coins = db.Column(db.Integer, nullable=False, default=100)
    status = db.Column(db.String(16), nullable=False, default="draft")  # draft|published
    tree_json = db.Column(db.Text, nullable=False, default="{}")
    # approved levels imported from the workbook: read-only in the app, only
    # `flask import-xlsx` changes them
    locked = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    # derived from tree_json on every flush (see _sync_level_index), so the level
    # list doesn't parse every tree; NULL only until the startup backfill ran
    word_total = db.Column(db.Integer, nullable=True)
    hidden_total = db.Column(db.Integer, nullable=True)

    created_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_by_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow, nullable=False)

    created_by = db.relationship("User", foreign_keys=[created_by_id])
    updated_by = db.relationship("User", foreign_keys=[updated_by_id])
    word_rows = db.relationship("LevelWord", cascade="all, delete-orphan")

    @property
    def tree(self):
        try:
            return json.loads(self.tree_json)
        except (TypeError, ValueError):
            return {}

    @tree.setter
    def tree(self, value):
        self.tree_json = json.dumps(value, ensure_ascii=False)

    def hidden_count(self):
        def walk(node):
            if not isinstance(node, dict):
                return 0
            n = 1 if node.get("hidden") else 0
            for child in node.get("children") or []:
                n += walk(child)
            return n

        return walk(self.tree)

    def word_count(self):
        def walk(node):
            if not isinstance(node, dict):
                return 0
            return 1 + sum(walk(c) for c in node.get("children") or [])

        tree = self.tree
        return walk(tree) if tree else 0

    def to_summary(self):
        return {
            "id": self.id,
            "number": self.number,
            "name": self.name,
            "moves": self.moves,
            "coins": self.coins,
            "status": self.status,
            "locked": bool(self.locked),
            "words": self.word_total if self.word_total is not None else self.word_count(),
            "hidden": self.hidden_total if self.hidden_total is not None else self.hidden_count(),
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }

    def to_dict(self):
        data = self.to_summary()
        data["tree"] = self.tree
        data["updated_by"] = self.updated_by.username if self.updated_by else None
        return data

    def to_export(self):
        """The portable level format — same shape the standalone designer emits."""
        return {
            "level": self.number,
            "name": self.name,
            "moves": self.moves,
            "coins": self.coins,
            "status": self.status,
            "hiddenCount": self.hidden_count(),
            "tree": self.tree,
        }

    def index_values(self):
        """(distinct uppercase words, word count, hidden count) of the tree."""
        tree = self.tree
        words, stack = set(), [tree] if isinstance(tree, dict) else []
        while stack:
            node = stack.pop()
            word = str(node.get("word") or "").strip().upper()[:LevelWord.MAX_LEN]
            if word:
                words.add(word)
            stack += [c for c in node.get("children") or [] if isinstance(c, dict)]
        return words, self.word_count(), self.hidden_count()

    def sync_index(self):
        """Refresh the stored counts and the word index from the tree."""
        wanted, self.word_total, self.hidden_total = self.index_values()
        # diff instead of replace: a delete and an insert of the same
        # (level_id, word) key in one flush would clash
        for row in list(self.word_rows):
            if row.word in wanted:
                wanted.discard(row.word)
            else:
                self.word_rows.remove(row)
        self.word_rows.extend(LevelWord(word=w) for w in sorted(wanted))


class LevelWord(db.Model):
    """One row per distinct word per level: "which levels use this word" is an
    indexed lookup instead of a scan of every tree."""

    __tablename__ = "level_words"
    MAX_LEN = 120

    level_id = db.Column(db.Integer, db.ForeignKey("levels.id", ondelete="CASCADE"), primary_key=True)
    word = db.Column(db.String(MAX_LEN), primary_key=True, index=True)


@event.listens_for(Session, "before_flush")
def _sync_level_index(session, _flush_context, _instances):
    # every write path (API, AI, import, CLI, tests) goes through a flush, so
    # this is the one place that keeps the index honest
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, Level) and (
            obj in session.new or inspect(obj).attrs.tree_json.history.has_changes()
        ):
            obj.sync_index()
