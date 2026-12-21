from typing import Any, Generic, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

T = TypeVar("T")


class SqlAlchemyBaseRepository(Generic[T]):
    """Generic SQLAlchemy Base Repository for data access abstraction.

    Defines a base SQLAlchemy repository class with generics to provide
    a base repository from which all future SQLAlchemy repositories can inherit.

    Follows a Repository Pattern:
        - Defines an interface layer between business logic (service) and database.
        - Abstracts data access logic using a common interface.
        - Concrete implementations (e.g., for SQLAlchemy) handle the storage specifics.
    """

    def __init__(self, model: type[T], session: AsyncSession):
        """Initialize the repository.

        Args:
            model: The SQLAlchemy model class this repository handles.
            session: The asynchronous database session.
        """
        self.model = model
        self.session = session

    async def get(self, id: Any) -> T | None:
        """Retrieve a single entity by its primary key.

        Args:
            id: The primary key of the entity.

        Returns:
            The entity if found, otherwise None.
        """
        return await self.session.get(self.model, id)

    async def create(self, entity: T) -> T:
        """Add a new entity to the database.

        Args:
            entity: The model instance to persist.

        Returns:
            The persisted entity with populated fields (e.g., ID).
        """
        self.session.add(entity)
        await self.session.flush()
        return entity
