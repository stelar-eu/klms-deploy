import json
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from stelar.deploy import feature_model
from stelar.deploy.cli import app
from stelar.deploy.cli_handlers import lake_product as lake_product_cli
from stelar.deploy.models.product import (
    Product,
    ProductValidationFailure,
    ProductValidator,
)
from stelar.deploy.operations import (
    add_lake_environment,
    minimal_product,
    product_to_fullspec,
)
from stelar.deploy.operations.minimal_product import (
    CommandError,
    DEFAULT_MINIMAL_SECRET_NAMES,
    InferredStorageClasses,
    MinimalProductConfig,
    MinimalSecretNames,
    build_minimal_product,
    infer_storage_classes_from_cluster,
)


runner = CliRunner()


def make_workspace(path):
    path.mkdir()
    (path / "jsonnetfile.json").write_text("{}\n", encoding="utf-8")
    template_dir = path / "vendor" / "lib" / "environment_templates"
    template_dir.mkdir(parents=True)
    (template_dir / "main_template.jsonnet").write_text(
        'local build_lake = import "lib/util/build_lake.libsonnet";\n'
        'local environment_spec = import "./spec.json";\n'
        '\n'
        'build_lake(environment_spec)\n',
        encoding="utf-8",
    )
    return path


def minimal_config(**overrides) -> MinimalProductConfig:
    values = {
        "root_domain": "example.test",
        "primary_subdomain": "klms",
        "keycloak_subdomain": "kc",
        "minio_api_subdomain": "minio",
        "registry_subdomain": "img",
        "scheme": "https",
        "cluster_issuer": "letsencrypt-prod",
        "dynamic_storage_class": "longhorn",
        "provisioning_storage_class": "longhorn",
        "insecure_minio_client": "false",
        "smtp_server": "smtp.example.test",
        "smtp_port": "587",
        "smtp_username": "operator",
        "secret_names": None,
    }
    values.update(overrides)
    return MinimalProductConfig(**values)


def test_build_minimal_product_validates_against_feature_model():
    product = build_minimal_product(minimal_config())
    fullspec = ProductValidator(feature_model).validate(Product.model_validate(product))
    klms = fullspec["klms"]

    assert klms["optional_components"] == []
    assert "cluster" not in klms
    assert klms["postgres"]["volume"] == ["pvc"]
    assert klms["solr"]["volume"] == ["pvc"]
    assert klms["minio"]["volume"] == ["pvc"]
    assert klms["ingress"]["ingress_controller"] == ["nginx"]
    assert klms["ingress"]["tls"] == ["cert_manager"]
    assert klms["ingress"]["cert_manager"]["ClusterIssuer"] == "letsencrypt-prod"
    assert "manual_tls" not in klms["ingress"]
    assert klms["minio"]["API_DOMAIN"] == "https://minio.example.test"
    assert klms["minio"]["CONSOLE_DOMAIN"] == "https://klms.example.test/s3"
    assert klms["minio"]["IMAGE"] == "stelareu/minio:latest"


@pytest.mark.parametrize("selection", [[], {}])
def test_lake_create_omits_empty_legacy_cluster_group(tmp_path, selection):
    workspace = make_workspace(tmp_path / "workspace")
    add_lake_environment("dev", workspace)
    product = build_minimal_product(minimal_config())
    product["spec"]["cluster"] = selection
    product_path = workspace / "previous.yaml"
    product_path.write_text(yaml.safe_dump(product), encoding="utf-8")

    fullspec = product_to_fullspec(product_path, "dev", workspace)

    assert "cluster" not in fullspec["klms"]
    saved = json.loads((workspace / "dev" / "previous.json").read_text())
    assert saved == product


def test_lake_create_rejects_removed_cluster_selections(tmp_path):
    workspace = make_workspace(tmp_path / "workspace")
    add_lake_environment("dev", workspace)
    product = build_minimal_product(minimal_config())
    product["spec"]["cluster"] = ["prometheus", "grafana"]
    product_path = workspace / "previous.yaml"
    product_path.write_text(yaml.safe_dump(product), encoding="utf-8")

    with pytest.raises(ProductValidationFailure, match="Unexpected field cluster"):
        product_to_fullspec(product_path, "dev", workspace)
    assert not (workspace / "dev" / "previous_fullspec.json").exists()


def test_build_minimal_product_omits_defaulted_secret_names_from_product():
    product = build_minimal_product(minimal_config())
    spec = product["spec"]

    defaulted_secret_names = {
        "postgres": {
            "POSTGRES_DB_PASSWORD_SECRET_NAME",
            "CKAN_DB_PASSWORD_SECRET_NAME",
            "DATASTORE_DB_PASSWORD_SECRET_NAME",
            "KEYCLOAK_DB_PASSWORD_SECRET_NAME",
            "QUAY_DB_PASSWORD_SECRET_NAME",
        },
        "api": {
            "SMTP_PASSWORD_SECRET_NAME",
            "SESSION_SECRET_KEY_SECRET_NAME",
        },
        "ckan": {
            "CKAN_ADMIN_PASSWORD_SECRET_NAME",
            "CKAN_AUTH_SECRET_NAME",
        },
        "keycloak": {"KEYCLOAK_ROOT_PASSWORD_SECRET_NAME"},
        "minio": {"MINIO_ROOT_PASSWORD_SECRET_NAME"},
    }

    for section, fields in defaulted_secret_names.items():
        assert fields.isdisjoint(spec[section])

    fullspec = ProductValidator(feature_model).validate(Product.model_validate(product))
    klms = fullspec["klms"]
    assert klms["postgres"]["POSTGRES_DB_PASSWORD_SECRET_NAME"] == "postgresdb-secret"
    assert klms["postgres"]["CKAN_DB_PASSWORD_SECRET_NAME"] == "ckandb-secret"
    assert klms["postgres"]["DATASTORE_DB_PASSWORD_SECRET_NAME"] == "datastoredb-secret"
    assert klms["postgres"]["KEYCLOAK_DB_PASSWORD_SECRET_NAME"] == "keycloakdb-secret"
    assert klms["postgres"]["QUAY_DB_PASSWORD_SECRET_NAME"] == "quaydb-secret"
    assert klms["api"]["SMTP_PASSWORD_SECRET_NAME"] == "smtpapi-secret"
    assert klms["api"]["SESSION_SECRET_KEY_SECRET_NAME"] == "session-secret-key"
    assert klms["ckan"]["CKAN_ADMIN_PASSWORD_SECRET_NAME"] == "ckanadmin-secret"
    assert klms["ckan"]["CKAN_AUTH_SECRET_NAME"] == "ckan-auth-secret"
    assert klms["keycloak"]["KEYCLOAK_ROOT_PASSWORD_SECRET_NAME"] == "keycloakroot-secret"
    assert klms["minio"]["MINIO_ROOT_PASSWORD_SECRET_NAME"] == "minioroot-secret"


def test_build_minimal_product_emits_custom_secret_name_overrides():
    secret_names = dict(DEFAULT_MINIMAL_SECRET_NAMES)
    secret_names.update({
        "smtp_password_secret_name": "custom-smtp-secret",
        "minio_root_password_secret_name": "custom-minio-root-secret",
    })

    product = build_minimal_product(
        minimal_config(secret_names=MinimalSecretNames(**secret_names))
    )

    assert product["spec"]["api"] == {
        "SMTP_SERVER": "smtp.example.test",
        "SMTP_PORT": "587",
        "SMTP_USERNAME": "operator",
        "SMTP_PASSWORD_SECRET_NAME": "custom-smtp-secret",
    }
    assert product["spec"]["minio"]["MINIO_ROOT_PASSWORD_SECRET_NAME"] == "custom-minio-root-secret"
    assert "POSTGRES_DB_PASSWORD_SECRET_NAME" not in product["spec"]["postgres"]


def test_build_minimal_product_uses_no_tls_for_http():
    product = build_minimal_product(
        minimal_config(scheme="http", cluster_issuer="ignored")
    )
    fullspec = ProductValidator(feature_model).validate(Product.model_validate(product))
    klms = fullspec["klms"]

    assert "CLUSTER_ISSUER" not in klms
    assert klms["ingress"]["tls"] == ["no_tls"]
    assert "cert_manager" not in klms["ingress"]
    assert klms["minio"]["INSECURE_MC_CLIENT"] == "true"


def test_build_minimal_product_forces_insecure_minio_for_http():
    product = build_minimal_product(
        minimal_config(
            scheme="http",
            cluster_issuer="ignored",
            insecure_minio_client="false",
        )
    )

    assert product["spec"]["minio"]["INSECURE_MC_CLIENT"] == "true"



def test_build_minimal_product_rejects_invalid_https_insecure_minio_value():
    with pytest.raises(CommandError, match="Insecure MinIO client"):
        build_minimal_product(minimal_config(insecure_minio_client="maybe"))



def test_feature_model_rejects_short_minio_root_user():
    product = build_minimal_product(minimal_config())
    product["spec"]["minio"]["MINIO_ROOT_USER"] = "ab"

    with pytest.raises(ProductValidationFailure, match="MINIO_ROOT_USER"):
        ProductValidator(feature_model).validate(Product.model_validate(product))


def test_feature_model_rejects_multiple_tls_modes():
    product = build_minimal_product(minimal_config())
    product["spec"]["ingress"]["tls"] = ["cert_manager", "manual_tls"]
    product["spec"]["ingress"]["manual_tls"] = {
        "PRIMARY_TLS_SECRET_NAME": "klms-manual-tls",
        "KEYCLOAK_TLS_SECRET_NAME": "kc-manual-tls",
        "MINIO_API_TLS_SECRET_NAME": "minio-manual-tls",
        "REGISTRY_TLS_SECRET_NAME": "img-manual-tls",
    }

    with pytest.raises(ProductValidationFailure, match="Exactly one member of group tls"):
        ProductValidator(feature_model).validate(Product.model_validate(product))


def test_feature_model_accepts_manual_tls_secret_names():
    product = build_minimal_product(minimal_config())
    product["spec"]["ingress"].pop("cert_manager")
    product["spec"]["ingress"]["tls"] = ["manual_tls"]
    product["spec"]["ingress"]["manual_tls"] = {
        "PRIMARY_TLS_SECRET_NAME": "klms-manual-tls",
        "KEYCLOAK_TLS_SECRET_NAME": "kc-manual-tls",
        "MINIO_API_TLS_SECRET_NAME": "minio-manual-tls",
        "REGISTRY_TLS_SECRET_NAME": "img-manual-tls",
    }

    fullspec = ProductValidator(feature_model).validate(Product.model_validate(product))

    assert fullspec["klms"]["ingress"]["tls"] == ["manual_tls"]
    assert fullspec["klms"]["ingress"]["manual_tls"] == {
        "PRIMARY_TLS_SECRET_NAME": "klms-manual-tls",
        "KEYCLOAK_TLS_SECRET_NAME": "kc-manual-tls",
        "MINIO_API_TLS_SECRET_NAME": "minio-manual-tls",
        "REGISTRY_TLS_SECRET_NAME": "img-manual-tls",
    }


def test_feature_model_requires_manual_tls_secret_names():
    product = build_minimal_product(minimal_config())
    product["spec"]["ingress"].pop("cert_manager")
    product["spec"]["ingress"]["tls"] = ["manual_tls"]
    product["spec"]["ingress"]["manual_tls"] = {
        "PRIMARY_TLS_SECRET_NAME": "klms-manual-tls",
    }

    with pytest.raises(ProductValidationFailure, match="KEYCLOAK_TLS_SECRET_NAME"):
        ProductValidator(feature_model).validate(Product.model_validate(product))



def test_infer_storage_classes_from_cluster_uses_default_storage_class(monkeypatch):
    storage_class = make_storage_class(
        "fast",
        {"storageclass.kubernetes.io/is-default-class": "true"},
    )
    monkeypatch.setattr(
        minimal_product.kube_config,
        "list_kube_config_contexts",
        lambda: ([{"name": "dev"}], {"name": "dev"}),
    )
    monkeypatch.setattr(
        minimal_product.kube_config,
        "load_kube_config",
        lambda *, context: None,
    )
    monkeypatch.setattr(
        minimal_product.kube_client,
        "StorageV1Api",
        lambda: SimpleNamespace(
            list_storage_class=lambda: SimpleNamespace(items=[storage_class])
        ),
    )

    inferred = infer_storage_classes_from_cluster()

    assert inferred == InferredStorageClasses(
        context="dev",
        dynamic_storage_class="fast",
        provisioning_storage_class="fast",
    )


def test_infer_storage_classes_from_cluster_prefers_known_storage_name(monkeypatch):
    storage_classes = [make_storage_class("zzz"), make_storage_class("longhorn")]
    monkeypatch.setattr(
        minimal_product.kube_config,
        "list_kube_config_contexts",
        lambda: ([{"name": "dev"}], {"name": "dev"}),
    )
    monkeypatch.setattr(
        minimal_product.kube_config,
        "load_kube_config",
        lambda *, context: None,
    )
    monkeypatch.setattr(
        minimal_product.kube_client,
        "StorageV1Api",
        lambda: SimpleNamespace(
            list_storage_class=lambda: SimpleNamespace(items=storage_classes)
        ),
    )

    inferred = infer_storage_classes_from_cluster("dev")

    assert inferred.dynamic_storage_class == "longhorn"
    assert inferred.provisioning_storage_class == "longhorn"


def test_lake_create_minimal_cli_generates_product_without_secret_values(tmp_path):
    workspace = make_workspace(tmp_path / "workspace")
    add_lake_environment("dev", workspace)
    product_path = workspace / "dev" / "minimal.json"

    result = runner.invoke(
        app,
        [
            "lake",
            "create",
            "--minimal",
            "minimal.json",
            "dev",
            "--workspace",
            str(workspace),
            "--namespace",
            "stelar-dev",
            "--context",
            "dev-context",
        ],
        input=(
            "https\n"
            "letsencrypt-prod\n"
            "longhorn\n"
            "csi-hostpath-sc\n"
            "example.test\n"
            "klms\n"
            "kc\n"
            "minio\n"
            "img\n"
            "false\n"
            "smtp.example.test\n"
            "587\n"
            "operator\n"
        ),
    )

    assert result.exit_code == 0, result.output
    assert "Updated environment context in spec.json" in result.output
    assert "Updated environment namespace in spec.json" in result.output
    assert "Wrote minimal product" in result.output
    assert '"klms"' not in result.output
    assert (workspace / "dev" / "minimal_fullspec.json").is_file()
    assert not (workspace / "dev" / "product.json").exists()
    assert not (workspace / "dev" / "product_fullspec.json").exists()
    assert "build_lake(environment_spec)" in (
        workspace / "dev" / "main.jsonnet"
    ).read_text(encoding="utf-8")
    spec = yaml.safe_load(
        (workspace / "dev" / "spec.json").read_text(encoding="utf-8")
    )
    assert "active_product" in spec["spec"]["stelar"]
    assert spec["spec"]["stelar"]["current_product"] == "minimal"
    assert spec["spec"]["contextNames"] == ["dev-context"]
    assert spec["spec"]["namespace"] == "stelar-dev"
    product = yaml.safe_load(product_path.read_text(encoding="utf-8"))
    assert "namespace" not in product["spec"]
    assert product["spec"]["dynamicStorageClass"] == "longhorn"
    assert product["spec"]["dynamic_volume_storage_class"] == "csi-hostpath-sc"
    assert "cluster" not in product["spec"]
    assert product["spec"]["optional_components"] == []
    assert product["spec"]["ingress"]["tls"] == ["cert_manager"]
    assert "manual_tls" not in product["spec"]["ingress"]
    assert "MINIO_ROOT_PASSWORD" not in product["spec"]["minio"]
    assert "SMTP_PASSWORD" not in product["spec"]["api"]
    assert "POSTGRES_DB_PASSWORD" not in product["spec"]["postgres"]
    assert not (workspace / "dev" / "product.secrets.yaml").exists()


def test_lake_create_minimal_cli_rejects_empty_target_before_writing_product(tmp_path):
    workspace = make_workspace(tmp_path / "workspace")
    add_lake_environment("dev", workspace)
    spec_before = json.loads((workspace / "dev" / "spec.json").read_text(encoding="utf-8"))

    result = runner.invoke(
        app,
        [
            "lake",
            "create",
            "--minimal",
            "minimal",
            "dev",
            "--workspace",
            str(workspace),
            "--namespace",
            " ",
        ],
        input="",
    )

    assert result.exit_code != 0
    assert "non-empty" in result.output
    assert not (workspace / "dev" / "minimal.json").exists()
    assert not (workspace / "dev" / "minimal_fullspec.json").exists()
    assert json.loads((workspace / "dev" / "spec.json").read_text(encoding="utf-8")) == spec_before


def test_lake_create_minimal_cli_can_infer_storage_from_cluster(tmp_path, monkeypatch):
    workspace = make_workspace(tmp_path / "workspace")
    add_lake_environment("dev", workspace)
    product_path = workspace / "dev" / "minimal.json"
    monkeypatch.setattr(
        lake_product_cli,
        "infer_storage_classes_from_cluster",
        lambda context: InferredStorageClasses(
            context=context,
            dynamic_storage_class="fast-storage",
            provisioning_storage_class="fast-storage",
        ),
    )

    result = runner.invoke(
        app,
        [
            "lake",
            "create",
            "--minimal",
            "minimal.json",
            "dev",
            "--workspace",
            str(workspace),
            "--infer-storage-from-cluster",
            "--context",
            "dev",
        ],
        input=(
            "http\n"
            "example.test\n"
            "klms\n"
            "kc\n"
            "minio\n"
            "img\n"
            "smtp.example.test\n"
            "465\n"
            "operator\n"
        ),
    )

    assert result.exit_code == 0, result.output
    product = yaml.safe_load(product_path.read_text(encoding="utf-8"))

    spec = yaml.safe_load((workspace / "dev" / "spec.json").read_text(encoding="utf-8"))

    assert "Inferred storage classes from 'dev'" in result.output
    assert "Updated environment context in spec.json" in result.output
    assert "Updated environment namespace in spec.json" not in result.output
    assert spec["spec"]["contextNames"] == ["dev"]
    assert "namespace" not in product["spec"]
    assert product["spec"]["dynamicStorageClass"] == "fast-storage"
    assert product["spec"]["dynamic_volume_storage_class"] == "fast-storage"
    assert "CLUSTER_ISSUER" not in product["spec"]
    assert product["spec"]["ingress"]["tls"] == ["no_tls"]
    assert "manual_tls" not in product["spec"]["ingress"]
    assert product["spec"]["minio"]["INSECURE_MC_CLIENT"] == "true"


def test_lake_manual_tls_template_cli_writes_sample_without_creating_cert_dirs(
    tmp_path,
):
    output = tmp_path / "manual_tls.yaml"

    result = runner.invoke(app, ["lake", "manual-tls-template", str(output)])

    assert result.exit_code == 0, result.output
    assert "Wrote manual TLS sample" in result.output
    assert "tls.crt" in result.output
    assert "tls.key" in result.output
    data = yaml.safe_load(output.read_text(encoding="utf-8"))
    assert data["manual_tls"]["primary"] == "./certs/primary"
    assert data["manual_tls"]["registry"] == "./certs/registry"
    assert not (tmp_path / "certs").exists()


def test_lake_manual_tls_template_cli_rejects_existing_file(tmp_path):
    output = tmp_path / "manual_tls.yaml"
    output.write_text("existing", encoding="utf-8")

    result = runner.invoke(app, ["lake", "manual-tls-template", str(output)])

    assert result.exit_code != 0
    assert "already exists" in result.output
    assert output.read_text(encoding="utf-8") == "existing"


def test_lake_create_minimal_cli_custom_secret_names_prompts_for_names(tmp_path):
    workspace = make_workspace(tmp_path / "workspace")
    add_lake_environment("dev", workspace)
    product_path = workspace / "dev" / "minimal.json"

    result = runner.invoke(
        app,
        [
            "lake",
            "create",
            "--minimal",
            "minimal.json",
            "dev",
            "--workspace",
            str(workspace),
            "--custom-secret-names",
        ],
        input=(
            "https\n"
            "letsencrypt-prod\n"
            "longhorn\n"
            "csi-hostpath-sc\n"
            "example.test\n"
            "klms\n"
            "kc\n"
            "minio\n"
            "img\n"
            "false\n"
            "smtp.example.test\n"
            "587\n"
            "operator\n"
            "custom-postgres-secret\n"
            "custom-ckan-db-secret\n"
            "custom-datastore-secret\n"
            "custom-keycloak-db-secret\n"
            "custom-quay-db-secret\n"
            "custom-smtp-secret\n"
            "custom-session-secret\n"
            "custom-ckan-admin-secret\n"
            "custom-ckan-auth-secret\n"
            "custom-keycloak-root-secret\n"
            "custom-minio-root-secret\n"
        ),
    )

    assert result.exit_code == 0, result.output
    assert "Secret name overrides" in result.output
    product = yaml.safe_load(product_path.read_text(encoding="utf-8"))

    assert product["spec"]["postgres"]["POSTGRES_DB_PASSWORD_SECRET_NAME"] == "custom-postgres-secret"
    assert product["spec"]["api"]["SMTP_PASSWORD_SECRET_NAME"] == "custom-smtp-secret"
    assert product["spec"]["ckan"]["CKAN_AUTH_SECRET_NAME"] == "custom-ckan-auth-secret"
    assert product["spec"]["minio"]["MINIO_ROOT_PASSWORD_SECRET_NAME"] == "custom-minio-root-secret"
    assert "POSTGRES_DB_PASSWORD" not in product["spec"]["postgres"]
    assert "SMTP_PASSWORD" not in product["spec"]["api"]
    assert "MINIO_ROOT_PASSWORD" not in product["spec"]["minio"]
    assert not (workspace / "dev" / "product.secrets.yaml").exists()


def make_storage_class(name: str, annotations: dict[str, str] | None = None):
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            annotations=annotations or {},
        )
    )
