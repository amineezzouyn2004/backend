from sqlalchemy.orm import Session

from app.config import Settings
from app.models.order import Order, OrderStatus
from app.repositories.orders import OrderRepository
from app.services.ads_tracking import queue_confirmed_purchase
from app.services.lifecycle import InvalidTransition, transition_order


class OrderNotFound(ValueError):
    pass


def confirm_order(
    db: Session,
    settings: Settings,
    public_reference: str,
    *,
    actor_id: str,
) -> Order:
    order = OrderRepository(db).find_by_public_reference(public_reference)
    if order is None:
        raise OrderNotFound(public_reference)
    history = transition_order(
        order,
        OrderStatus.CONFIRMED,
        reason_code="admin_confirmed",
        actor_type="admin",
        actor_id=actor_id,
    )
    db.add(history)
    db.flush()
    queue_confirmed_purchase(db, settings, order)
    db.commit()
    db.refresh(order)
    return order


__all__ = ["InvalidTransition", "OrderNotFound", "confirm_order"]
