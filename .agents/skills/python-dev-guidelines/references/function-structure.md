# Function Structure

Read this reference when writing a multi-step function, splitting an existing one,
or laying out or reordering a module.

- Split self-contained work into small, well-named functions, and build larger functions
  from them, so that a reader can understand what a larger function does from its body
  alone, without reading the details.

  Avoid: the overall flow is buried among validation, arithmetic and persistence details.

  ```python
  async def submit_order(session: AsyncSession, user_id: str, items: list[Item]) -> Order:
      user = await session.get(User, user_id)
      if user is None or not user.active:
          raise PermissionError("Inactive account")
      if not items:
          raise ValueError("Order has no items")
      total = Decimal(0)
      for item in items:
          if item.quantity <= 0:
              raise ValueError(f"Invalid quantity for {item.sku}")
          total += item.unit_price * item.quantity
      if total > user.credit_limit:
          raise ValueError("Order exceeds credit limit")
      order = Order(user_id=user.id, total=total, items=items)
      session.add(order)
      await session.flush()
      return order
  ```

  Prefer: the body reads as the steps of submitting an order, and each step's details
  live in its own function.

  ```python
  async def submit_order(session: AsyncSession, user_id: str, items: list[Item]) -> Order:
      user = await _active_user(session, user_id)
      _validate_items(items)
      total = _order_total(items)
      _require_within_credit(user, total)
      order = Order(user_id=user.id, total=total, items=items)
      session.add(order)
      await session.flush()
      return order


  def _validate_items(items: list[Item]) -> None:
      if not items:
          raise ValueError("Order has no items")
      for item in items:
          if item.quantity <= 0:
              raise ValueError(f"Invalid quantity for {item.sku}")


  def _order_total(items: list[Item]) -> Decimal:
      return sum((item.unit_price * item.quantity for item in items), Decimal(0))
  ```

- Name each helper so its name tells the whole truth, including the ways it can fail
  or change state. A reader of the caller should never be surprised by what a helper does.

  Avoid: a name that sounds pure but validates and raises.

  ```python
  total = _order_total(items)  # also raises ValueError on empty or invalid items
  ```

  Prefer: split the check out, or put it in the name.

  ```python
  _validate_items(items)
  total = _order_total(items)  # pure arithmetic
  ```

- Extract a function only when it has a purpose you can name at a higher level than
  its body. Do not wrap one or two obvious lines just to give them a name.

  Avoid: helpers whose names restate their code, forcing the reader to jump around.

  ```python
  def _add_to_session(session: AsyncSession, order: Order) -> None:
      session.add(order)
  ```

  Prefer: leave trivial steps inline; extract when the step is a meaningful unit
  (several lines, a business rule, or something likely to grow).

- Keep control flow that changes the outcome of the whole operation in the top-level
  function: transactions and commits, retries, locking, and try/except blocks that
  decide success or failure. Don't hide these inside helpers. Repository methods stage
  changes and never commit; the service or worker that started the operation
  commits.

## Module layout

Order a module so it reads from the top down: a reader starts with what the module
offers and stops once they have enough detail.

1. A module docstring that says what the module owns. For a large module, add a short
   map of its groups of functions or methods and who calls each group.
2. Imports, then constants.
3. Public types and errors. Signatures need them defined first.
4. Public functions, in the order a caller uses them.
5. Each private helper directly below the first function that calls it, in the order
   they are called. Helpers that several groups share go in a labelled section at the
   end.

Lay out a class the same way: the constructor, then each public method followed by its
helpers, then the shared helpers.

Avoid: helpers first, so the entry point is at the bottom.

```python
def _order_total(items: list[Item]) -> Decimal: ...


def _validate_items(items: list[Item]) -> None: ...


async def submit_order(session: AsyncSession, user_id: str, items: list[Item]) -> Order: ...
```

Prefer: the entry point first, each helper below it in call order.

```python
async def submit_order(session: AsyncSession, user_id: str, items: list[Item]) -> Order: ...


def _validate_items(items: list[Item]) -> None: ...


def _order_total(items: list[Item]) -> Decimal: ...
```

When a module grows large, split it only where its groups share no state, locks or
transactions. If they share them, keep the module whole, put it in this order and add
the docstring map.
