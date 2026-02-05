import numpy as np
import logging
from typing import List, Tuple, Dict, Optional
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

@dataclass
class IndexEntry:
    key: str
    binary_vector: np.ndarray # Packed uint8 array

class QuantizedIndex:
    """
    In-memory Binary Quantized Index for fast ANN search.
    Reduces vector size by 32x (float32 -> 1 bit) and uses Hamming distance.
    """
    def __init__(self, output_dim: int = 768):
        self.entries: List[IndexEntry] = []
        self.output_dim = output_dim
        # Precompute bit count lookup table for fast Hamming distance
        self._bit_count_table = np.array([bin(x).count('1') for x in range(256)], dtype=np.uint8)

    def add(self, key: str, vector: np.ndarray) -> None:
        """Quantize and add vector to index."""
        try:
            # Binary Quantization: 1 if > 0 else 0
            # We pack bits into uint8 for memory efficiency
            binary = np.packbits((vector > 0).astype(np.uint8))
            
            # Update existing or append new
            for i, entry in enumerate(self.entries):
                if entry.key == key:
                    self.entries[i].binary_vector = binary
                    return
            
            self.entries.append(IndexEntry(key, binary))
            
        except Exception as e:
            logger.error(f"Failed to add to index: {e}")

    def remove(self, key: str) -> None:
        """Remove key from index."""
        self.entries = [e for e in self.entries if e.key != key]

    def search(self, query: np.ndarray, top_k: int = 50) -> List[Tuple[str, float]]:
        """
        Fast ANN search using Hamming Distance.
        Returns list of (key, score). Score is roughly correlated to cosine similarity.
        """
        if not self.entries:
            return []

        start_time = time.time()
        
        # Quantize query
        q_binary = np.packbits((query > 0).astype(np.uint8))
        
        # Stack all index vectors: shape (N, 96) for 768 dim
        # This copies memory, in production use a pre-allocated buffer
        index_matrix = np.stack([e.binary_vector for e in self.entries])
        
        # XOR to find differing bits
        xor_result = np.bitwise_xor(index_matrix, q_binary)
        
        # Count set bits (Hamming distance)
        # Using precomputed lookup table is faster than looping
        distances = self._bit_count_table[xor_result].sum(axis=1)
        
        # Convert distance to similarity score (max bits - distance)
        # Normalizing to 0-1 range roughly
        max_dist = self.output_dim
        scores = 1.0 - (distances / max_dist)
        
        # Get Top K indices
        # unsorted top k is O(N) which is fine for small-medium N
        # For very large N, partition is better
        if len(scores) <= top_k:
            top_indices = np.arange(len(scores))
        else:
            top_indices = np.argpartition(scores, -top_k)[-top_k:]
            
        # Sort the top k
        results = []
        for idx in top_indices:
            results.append((self.entries[idx].key, float(scores[idx])))
            
        results.sort(key=lambda x: x[1], reverse=True)
        
        # logger.debug(f"Index search took {(time.time() - start_time)*1000:.2f}ms for {len(self.entries)} items")
        return results

    def clear(self) -> None:
        self.entries = []
