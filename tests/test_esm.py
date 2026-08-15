"""
Script de validacao do ESM1vPredictor.
Roda fora do Docker — execute no ambiente local com torch instalado:

    pip install torch fair-esm
    python test_esm.py

Na primeira execucao faz download dos pesos (~1.5GB).
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.esm_predictor import ESM1vPredictor

# Sequencia da p53 (TP53) — proteina classica para testes de patogenicidade
SEQ_TP53 = (
    "MEEPQSDPSVEPPLSQETFSDLWKLLPENNVLSPLPSQAMDDLMLSPDDIEQWFTEDP"
    "GPDEAPRMPEAAPPVAPAPAAPTPAAPAPAPSWPLSSSVPSQKTYQGSYGFRLGFLHSGT"
    "AKSVTCTYSPALNKMFCQLAKTCPVQLWVDSTPPPGTRVRAMAIYKQSQHMTEVVRRCPH"
    "HERCSDSDGLAPPQHLIRVEGNLRVEYLDDRNTFRHSVVVPYEPPEVGSDCTTIHYNYMC"
    "NSSCMGGMNRRPILTIITLEDSSGNLLGRNSFEVRVCACPGRDRRTEEENLRKKGEPHHEL"
    "PPGSTKRALPNNTSSSPQPKKKPLDGEYFTLQIRGRERFEMFRELNEALELKDAQAGKEPG"
    "GSRAHSSHLKSKKGQSTSRHKKLMFKTEGPDSD"
)

print("Carregando ESM-1v (primeira vez faz download dos pesos)...")
predictor = ESM1vPredictor()

casos = [
    # (posicao, old_aa, new_aa, descricao_esperada)
    (175, "R", "H", "R175H — mutacao deleteria classica da p53"),
    (248, "R", "W", "R248W — mutacao deleteria classica da p53"),
    (72, "P", "R", "P72R — polimorfismo comum, provavelmente neutro"),
]

print("\nResultados:")
print(f"{'Mutacao':<12} {'Score':>8}  {'Interpretacao'}")
print("-" * 50)
for pos, old, new, desc in casos:
    try:
        score = predictor.predict(SEQ_TP53, pos, old, new)
        interpretacao = "deleteria" if score < -1.0 else "neutra/benigna"
        print(f"{old}{pos}{new:<6}  {score:>8.4f}  {interpretacao} ({desc})")
    except Exception as e:
        print(f"{old}{pos}{new:<6}  ERRO: {e}")

print("\nValidacao concluida.")
