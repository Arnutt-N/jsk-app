import { useEffect, useState } from 'react'

import { TOPIC_OPTIONS } from '@/lib/constants/categories'
import { loadTaxonomy, type TaxonomyTable } from '@/lib/taxonomy'

/** The shared topic list staff edit in /admin/taxonomy; the built-in copy until it loads. */
export function useTaxonomy(): TaxonomyTable {
  const [taxonomy, setTaxonomy] = useState<TaxonomyTable>(TOPIC_OPTIONS)
  useEffect(() => {
    let cancelled = false
    void loadTaxonomy().then((table) => {
      if (!cancelled) setTaxonomy(table)
    })
    return () => {
      cancelled = true
    }
  }, [])
  return taxonomy
}
