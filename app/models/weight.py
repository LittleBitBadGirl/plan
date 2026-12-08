from sqlalchemy import Column, Date, DateTime, Float, Integer
from sqlalchemy.sql import func

from app.models.base import Base


class WeightLog(Base):
    """Запись веса: одна точка на день.

    Вера мерила вес и просила место для него на дашборде. Держим отдельной
    таблицей, а не задачей: это числовой ряд, из него считаются дельта,
    график и средний темп.
    """

    __tablename__ = "weight_logs"

    id = Column(Integer, primary_key=True, index=True)
    day = Column(Date, nullable=False, unique=True, index=True)
    weight_kg = Column(Float, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
