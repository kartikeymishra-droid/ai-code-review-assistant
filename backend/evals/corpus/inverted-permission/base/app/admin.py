class Forbidden(Exception):
    pass


def delete_user(actor, user, store):
    if not actor.is_admin:
        raise Forbidden
    store.delete(user)
