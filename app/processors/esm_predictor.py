import importlib.util
import os
import threading
import logging

logger = logging.getLogger(__name__)

# Disponibilidade conferida sem importar o torch; so o worker carrega a biblioteca ao usar o modelo
_TORCH_AVAILABLE = all(importlib.util.find_spec(m) is not None for m in ("torch", "esm"))
if not _TORCH_AVAILABLE:
    logger.info("torch ou fair-esm nao instalados, ESM-1v indisponivel")

MAX_SEQ_LEN = 1022
VALID_AAS = set("ACDEFGHIKLMNPQRSTVWY")
VALID_SEQ_CHARS = VALID_AAS | set("BXZUO")

_predictor_instance = None
_predictor_lock = threading.Lock()

def get_predictor() -> "ESM1vPredictor":
    """Retorna singleton do predictor, carregando o modelo na primeira chamada"""
    global _predictor_instance
    if _predictor_instance is None:
        with _predictor_lock:
            if _predictor_instance is None:
                _predictor_instance = ESM1vPredictor()
    return _predictor_instance

class ESM1vPredictor:
    def __init__(self):
        if not _TORCH_AVAILABLE:
            raise RuntimeError("torch and fair-esm are required for ESM-1v")
        import torch
        import esm as esm_lib

        # Limit CPU thread usage when configured in container environment
        torch_threads = os.getenv("TORCH_NUM_THREADS")
        if torch_threads and torch_threads.isdigit() and int(torch_threads) > 0:
            torch.set_num_threads(int(torch_threads))

        # TODO PROD: forcar 'cuda' se GPU disponivel no servidor
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        logger.info(f"Carregando ESM-1v no device: {self.device}")

        # Pesos de 7,8 GB baixados na primeira execucao para TORCH_HOME; a carga passa de 9 GB de RAM
        self.model, self.alphabet = esm_lib.pretrained.esm1v_t33_650M_UR90S_1()
        self.model = self.model.to(self.device)
        self.model.eval()
        self.batch_converter = self.alphabet.get_batch_converter()

        logger.info("ESM-1v carregado com sucesso")

    def predict(self, sequence: str, position: int, old_aa: str, new_aa: str) -> float:
        """
        Calcula score de patogenicidade para uma mutacao missense.

        Args:
            sequence:  sequencia completa da proteina (uppercase, max 1022 aa)
            position:  posicao 1-based do aminoacido mutado
            old_aa:    aminoacido original (1 letra, uppercase)
            new_aa:    aminoacido mutante (1 letra, uppercase)

        Returns:
            score float — negativo = deletério, positivo = neutro/ganho
        """
        if not sequence or any(ch not in VALID_SEQ_CHARS for ch in sequence.upper()):
            raise ValueError("Sequence contains invalid amino acid characters")
        if old_aa not in VALID_AAS:
            raise ValueError(f"Invalid reference amino acid: '{old_aa}'")
        if new_aa not in VALID_AAS:
            raise ValueError(f"Invalid mutant amino acid: '{new_aa}'")
        if position < 1 or position > len(sequence):
            raise ValueError(f"Position {position} is out of sequence range")
        if sequence[position - 1].upper() != old_aa:
            raise ValueError(
                f"old_aa '{old_aa}' does not match the amino acid at position {position} "
                f"in the sequence (found: '{sequence[position - 1]}')"
            )

        # aplica janela centrada na posicao para sequencias longas (> 1022 aa)
        if len(sequence) > MAX_SEQ_LEN:
            crop_start = max(0, position - 512)
            crop_end = min(len(sequence), crop_start + MAX_SEQ_LEN)
            if crop_end - crop_start < MAX_SEQ_LEN and crop_start > 0:
                crop_start = max(0, crop_end - MAX_SEQ_LEN)
            
            orig_len = len(sequence)
            sequence = sequence[crop_start:crop_end]
            position = position - crop_start
            logger.warning(
                f"Sequencia truncada de {orig_len} para {len(sequence)} aa (janela a partir do indice {crop_start})"
            )

        # mascara a posicao para o modelo predizer
        seq_list = list(sequence)
        seq_list[position - 1] = "<mask>"
        masked = "".join(seq_list)

        import torch
        import torch.nn.functional as F

        _, _, tokens = self.batch_converter([("mutacao", masked)])
        tokens = tokens.to(self.device)

        with torch.no_grad():
            logits = self.model(tokens)["logits"]
            log_probs = F.log_softmax(logits, dim=-1)

        # token_idx = position porque o BOS ocupa indice 0
        token_idx = position
        if token_idx >= tokens.shape[1] or tokens[0, token_idx].item() != self.alphabet.mask_idx:
            raise ValueError("Sequence tokenization mismatch at target position")
        wt_score = log_probs[0, token_idx, self.alphabet.get_idx(old_aa)]
        mut_score = log_probs[0, token_idx, self.alphabet.get_idx(new_aa)]

        return (mut_score - wt_score).item()
