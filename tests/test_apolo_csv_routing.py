"""Roteamento de anexos .vcf/.csv pro importador de contatos do Apolo.

Bug que estes testes fecham: o bot desviava TODO `.csv` pro importador só pela
extensão. Dois code plugs de rádio (CSV do CHIRP) foram parar na caixa de
entrada do importador, que importou 0 contatos, e nunca chegaram ao agente.

Regra: `.vcf` sempre vai pro importador; `.csv` só se tiver cara de lista de
contatos; na dúvida, não desvia (devolve False e o anexo segue pro agente).

Rodar: .venv/bin/python -m pytest tests/test_apolo_csv_routing.py -q
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot import apolo_handlers
from bot.apolo_handlers import looks_like_contacts_csv

# Cabeçalho + linhas reais de um dos arquivos que ficaram presos.
CHIRP_CSV = (
    "Location,Name,Frequency,Duplex,Offset,Tone,rToneFreq,cToneFreq,DtcsCode,"
    "DtcsPolarity,RxDtcsCode,CrossMode,Mode,TStep,Skip,Power,Comment,URCALL,"
    "RPT1CALL,RPT2CALL,DVCODE\n"
    "0,SUMARE,146.950000,-,0.600000,,88.5,88.5,023,NN,023,Tone->Tone,FM,5.00,,"
    "High,PY1FFC Sumare - melhor aposta de Vila Isabel,,,,\n"
    "1,PY1MRA,145.290000,-,0.600000,,88.5,88.5,023,NN,023,Tone->Tone,FM,5.00,,"
    "4.0W,,,,,\n"
).encode()

GOOGLE_CSV = (
    "Name,Given Name,Family Name,Group Membership,E-mail 1 - Type,"
    "E-mail 1 - Value,Phone 1 - Type,Phone 1 - Value\n"
    "Fulano de Tal,Fulano,de Tal,* myContacts,Home,fulano@example.com,"
    "Mobile,+55 21 99999-0000\n"
).encode()


# ── função pura ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "content",
    [
        GOOGLE_CSV,
        "Nome;Telefone;E-mail\nFulano;21999990000;f@example.com\n".encode(),
        "\ufeffNome,Celular\nCiclana,21988887777\n".encode("utf-8"),
        "First Name,Last Name,Mobile Phone\nA,B,123\n".encode(),
        "Nome\tWhatsApp\nA\t21999990000\n".encode(),
        "Nome,Endereço de e-mail\nA,a@x.com\n".encode("latin-1"),
        # sem cabeçalho reconhecível, mas com e-mails nos dados
        "a,b\nFulano,fulano@example.com\nBeltrano,beltrano@example.org\n".encode(),
    ],
)
def test_reconhece_csv_de_contatos(content):
    assert looks_like_contacts_csv(content) is True


@pytest.mark.parametrize(
    "content",
    [
        CHIRP_CSV,
        b"Data,Valor,Hotel,Categoria\n2026-12-01,350.00,Copacabana,Viagem\n",
        b"Name,Frequency\nA,146.950000\nB,21999990000\n",  # numero nos dados nao conta
        b"Nome,Contato\nA,a@x.com\n",  # um e-mail so: na duvida, nao desvia
        b"",
        b"\x00\x01\x02binario",
    ],
)
def test_nao_desvia_o_que_nao_e_contato(content):
    assert looks_like_contacts_csv(content) is False


def test_linha_cortada_no_limite_nao_quebra():
    big = b"Name,Frequency\n" + b"A,146.950000\n" * 2000
    assert looks_like_contacts_csv(big[: apolo_handlers._CSV_SNIFF_BYTES]) is False


# ── roteamento em on_document_for_apolo ──────────────────────────────────────

def _fake(filename: str, content: bytes):
    tg_file = MagicMock()
    tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(content))

    async def _to_drive(custom_path: str):
        Path(custom_path).write_bytes(content)

    tg_file.download_to_drive = AsyncMock(side_effect=_to_drive)

    msg = MagicMock()
    msg.document = SimpleNamespace(file_name=filename, file_id="fid")
    msg.reply_text = AsyncMock()
    msg.reply_document = AsyncMock()
    update = SimpleNamespace(effective_message=msg)
    context = SimpleNamespace(bot=SimpleNamespace(get_file=AsyncMock(return_value=tg_file)))
    return update, context, msg


@pytest.fixture
def kobe_home(tmp_path, monkeypatch):
    # `_kobe_home` só aceita a env se ela parecer raiz do Kobe (tem bot/);
    # sem isso cairia na raiz real do repo e o teste gravaria lá.
    home = tmp_path / "kobe"
    (home / "bot").mkdir(parents=True)
    monkeypatch.setenv("KOBE_HOME", str(home))
    assert apolo_handlers._kobe_home() == home
    return home


@pytest.fixture
def importer(monkeypatch, tmp_path):
    peneira = tmp_path / "peneira.md"
    peneira.write_text("# peneira\n")
    run = AsyncMock(return_value=(0, json.dumps({"peneira_path": str(peneira)}), ""))
    monkeypatch.setattr(apolo_handlers, "_run_apolo_script", run)
    return run


def _run(coro):
    return asyncio.run(coro)


def test_vcf_vai_pro_importador(kobe_home, importer):
    update, context, _ = _fake("contatos.vcf", b"BEGIN:VCARD\nFN:A\nEND:VCARD\n")
    assert _run(apolo_handlers.on_document_for_apolo(update, context)) is True
    importer.assert_awaited_once()
    assert (kobe_home / "user-data/imports/_inbox/contatos.vcf").is_file()


def test_csv_de_contatos_vai_pro_importador(kobe_home, importer):
    update, context, _ = _fake("google.csv", GOOGLE_CSV)
    assert _run(apolo_handlers.on_document_for_apolo(update, context)) is True
    importer.assert_awaited_once()
    saved = kobe_home / "user-data/imports/_inbox/google.csv"
    assert saved.read_bytes() == GOOGLE_CSV


def test_csv_chirp_segue_pro_agente(kobe_home, importer):
    update, context, msg = _fake("Baofeng_UV-5R_20261205_v3.csv", CHIRP_CSV)
    assert _run(apolo_handlers.on_document_for_apolo(update, context)) is False
    importer.assert_not_awaited()
    msg.reply_text.assert_not_awaited()
    assert not (kobe_home / "user-data/imports/_inbox/Baofeng_UV-5R_20261205_v3.csv").exists()


def test_csv_com_falha_de_download_nao_desvia(kobe_home, importer):
    update, context, msg = _fake("x.csv", GOOGLE_CSV)
    context.bot.get_file = AsyncMock(side_effect=RuntimeError("rede"))
    assert _run(apolo_handlers.on_document_for_apolo(update, context)) is False
    importer.assert_not_awaited()
    msg.reply_text.assert_not_awaited()
