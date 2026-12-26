'use client'

import { Select } from '@/components/ui/Select'
import { cn } from '@/lib/utils'
import { topicsOf, type TaxonomyTable, type TopicChoice } from '@/lib/taxonomy'

interface TopicFieldsProps {
  /** Shared list from `useTaxonomy`, narrowed with `pickCategories` when only some types apply. */
  taxonomy: TaxonomyTable
  value: TopicChoice
  onChange: (next: TopicChoice) => void
  errors?: { category?: string; topic?: string }
  categoryLabel?: string
  topicLabel?: string
  /** Staff forms may leave the detail empty. */
  topicRequired?: boolean
  labelClassName?: string
  className?: string
}

const DEFAULT_LABEL_CLASS =
  'mb-1.5 block text-xs font-bold uppercase tracking-wide text-text-secondary'

const toOptions = (names: string[]) => names.map((name) => ({ value: name, label: name }))

/**
 * The one pair of topic selects (ประเภทเรื่อง → รายละเอียด) for every form that asks
 * what a citizen needs, so requests and bookings always offer the same list.
 */
export function TopicFields({
  taxonomy,
  value,
  onChange,
  errors = {},
  categoryLabel = 'เรื่องที่ขอรับความช่วยเหลือ',
  topicLabel = 'รายละเอียดเรื่อง',
  topicRequired = true,
  labelClassName = DEFAULT_LABEL_CLASS,
  className,
}: TopicFieldsProps) {
  const topics = topicsOf(taxonomy, value.category)

  return (
    <div className={cn('space-y-4', className)}>
      <div>
        <label htmlFor="topic_category" className={labelClassName}>
          {categoryLabel} <RequiredMark />
        </label>
        <Select
          id="topic_category"
          name="topic_category"
          value={value.category}
          onChange={(e) => onChange({ category: e.target.value, topic: '' })}
          options={toOptions(Object.keys(taxonomy))}
          placeholder="-- เลือกหัวข้อ --"
          state={errors.category ? 'error' : 'default'}
          errorMessage={errors.category}
          aria-invalid={errors.category ? true : undefined}
          required
        />
      </div>

      {topics.length > 0 && (
        <div>
          <label htmlFor="topic_subcategory" className={labelClassName}>
            {topicLabel} {topicRequired && <RequiredMark />}
          </label>
          <Select
            id="topic_subcategory"
            name="topic_subcategory"
            value={value.topic}
            onChange={(e) => onChange({ category: value.category, topic: e.target.value })}
            options={toOptions(topics)}
            placeholder="-- เลือกรายละเอียด --"
            state={errors.topic ? 'error' : 'default'}
            errorMessage={errors.topic}
            aria-invalid={errors.topic ? true : undefined}
            required={topicRequired}
          />
        </div>
      )}
    </div>
  )
}

function RequiredMark() {
  return (
    <span className="text-danger" aria-hidden="true">
      *
    </span>
  )
}
