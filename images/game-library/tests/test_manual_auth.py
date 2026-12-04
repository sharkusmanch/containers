def test_manual_alias_requires_admin_before_parsing(client, READ, ADMIN):
    response = client.post("/v1/aliases", headers=READ, content=b"{")
    assert response.status_code == 403
    response = client.post("/v1/aliases", headers=ADMIN, content=b"{")
    assert response.status_code == 422
